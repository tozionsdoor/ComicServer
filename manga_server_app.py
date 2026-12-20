"""
manga_server_app.py - 自炊ファイル配信サーバー（GUI版）
ZIP / RAR / CBZ / PDF / EPUB をスキャンして FastAPI + uvicorn で配信する
Android クライアントから Basic 認証で接続して閲覧できる
"""
import os
import sys
if not getattr(sys, "frozen", False):
    _keiri_python = os.environ.get("KEIRI_PYTHON")
    if _keiri_python:
        sys.path.insert(0, os.path.join(os.path.dirname(_keiri_python), "Lib", "site-packages"))

import asyncio
import atexit
import contextlib
import ctypes
import hashlib
import io
import ipaddress
import json
import logging
import queue
import re
import socket
import subprocess
import threading
import time
import webbrowser
import zipfile
import collections
from collections import OrderedDict
from pathlib import Path

import rarfile
import pymupdf
from PIL import Image
try:
    import pystray
    from PIL import ImageDraw
    _TRAY_AVAILABLE = True
except Exception:
    _TRAY_AVAILABLE = False   # pystray 未導入でもサーバー機能は動く（トレイ格納だけ無効）
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.responses import Response, HTMLResponse
import secrets
import base64
import uvicorn
import datetime

from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509 import load_pem_x509_certificate

# ─── 実行パス解決（PyInstaller化したexeでも正しく動くようにする） ─────────────
def _is_frozen() -> bool:
    """exeに固めた状態か。Nuitkaはsys.frozenを立てず__compiled__を付ける、
    PyInstallerはsys.frozenを立てる、と目印が違うので両方を見る。"""
    return getattr(sys, "frozen", False) or "__compiled__" in globals()

def _app_dir() -> Path:
    """exe本体（またはスクリプト）が置かれているディレクトリ。
    設定ファイル・TLS証明書など書き込み/永続化が必要なものはここに置く。
    ARCHIVE_APP_DIR環境変数が設定されていればそちらを優先する
    （同一PC上で複数インスタンスを別設定で並行運用するため）。"""
    override = os.environ.get("ARCHIVE_APP_DIR")
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    if _is_frozen():
        return Path(sys.executable).parent
    return Path(__file__).parent

def _resource_path(*parts: str) -> Path:
    """同梱した読み取り専用リソース（アイコン等）の場所。"""
    meipass = getattr(sys, "_MEIPASS", None)   # PyInstallerの展開先
    if meipass:
        return Path(meipass, *parts)
    if _is_frozen():
        # Nuitka standalone は同梱データをexeの隣へ置く
        return Path(sys.executable).parent.joinpath(*parts)
    return Path(__file__).parent.joinpath(*parts)

# ─── 定数 ────────────────────────────────────────────────────────────────────
UNRAR_PATH      = r"C:\Program Files\WinRAR\UnRAR.exe"
UNRAR_AVAILABLE = Path(UNRAR_PATH).exists()
if not UNRAR_AVAILABLE:
    _bundled_unrar = _resource_path("UnRAR.exe")
    if _bundled_unrar.exists():
        UNRAR_PATH = str(_bundled_unrar)
        UNRAR_AVAILABLE = True
if UNRAR_AVAILABLE:
    rarfile.UNRAR_TOOL = UNRAR_PATH

IMAGE_EXT    = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif'}
FITZ_EXT     = {'.pdf', '.epub'}   # PyMuPDF(fitz) でページをレンダリングして配信する形式
ARCHIVE_EXT  = {'.zip', '.rar', '.cbz', '.cbr', '.pdf', '.epub'}
MIN_FOLDER_IMAGES = 3   # この枚数以上の画像が直置きされたフォルダは「1冊の本」とみなす
COVER_W, COVER_H = 200, 280
PAGE_MAX     = 1800   # 長辺の最大ピクセル（スマホ向けリサイズ）

CONFIG_PATH = _app_dir() / "manga_server_config.json"
ICON_PATH   = _resource_path("assets", "icon", "app_icon.ico")
TRAY_ICON_PATH = _resource_path("assets", "icon", "tray_icon.png")
_SINGLE_INSTANCE_PORT = int(os.environ.get("ARCHIVE_IPC_PORT", 18765))   # localhost専用IPC（二重起動防止）。ARCHIVE_IPC_PORTで複数インスタンス運用可
_TLS_DIR    = _app_dir()          # 証明書はexeと同じフォルダに置く（永続化のため）
CERT_PATH   = _TLS_DIR / "server.crt"
KEY_PATH    = _TLS_DIR / "server.key"
CACHE_DIR   = Path.home() / ".manga_server" / "cache"  # ローカルに保存（NAS越しI/O回避）
PAGE_CACHE_DIR = CACHE_DIR / "pages"   # リサイズ済み本文ページのディスクキャッシュ
COVER_FAILED_PATH = CACHE_DIR / "cover_failed.json"  # 表紙が取れなかった本の控え
# 本文ページキャッシュの最大ファイル数（超過分は _trim_page_cache が削除）。
# 実測: 本ページ 1枚 約175KB、サムネイル(?w=) 1枚 約8KB。
# 10000 で概ね 1.7GB。旧型PCでも許容できる値としてここを既定にしている。
# 設定画面には出さない方針（「誰でも簡単に」がコンセプトで、容量の概念を
# 前提にした設定項目はユーザーを迷わせるだけのため）。
# なお「巻頭へ戻ると毎回遅い」問題の真因は上限ではなく削除順だったので、
# ここを大きくして誤魔化す必要はない → _trim_page_cache のコメント参照。
PAGE_CACHE_MAX = 10000

# ─── 版とサポート期限 ───────────────────────────────────────────────────────────
# このEXEの版。インストーラー(archive_setup.iss の AppVersion)と必ず揃える。
# 起動時に GitHub の最新リリースと比べ、古ければ画面とトレイで知らせる。
APP_VERSION = "1.2.6"
# この版を作った日。リリースのたびに必ず更新する（APP_VERSION と一緒に）。
# ここから _SUPPORT_GRACE_DAYS 日を過ぎ、support.json でも延長されていなければ、
# 外部からの直接接続を自動で止める（_evaluate_support 参照）。
APP_BUILD_DATE = "2026-12-20"

# ─── Firebase（シグナリング）開発者設定 ─────────────────────────────────────────
# 設計: 開発者の1プロジェクトを全ユーザー共通の"伝言板"にする。サーバーは匿名認証の
# 一般クライアントとして繋ぐ。api_key はクライアント鍵で秘匿情報ではない（アプリにも
# 同梱される）ため、ここ（＝全配布コピー共通の既定値）に直接書いてよい。
# 開発者は↓の2つを一度だけ記入すれば、配布した全サーバーが同じ伝言板を使う。
# （個別に変えたい場合のみ manga_server_config.json の "firebase" で上書き可能）
DEFAULT_FIREBASE: dict = {
    "api_key":      "AIzaSyCHz05od7Ta6wJFKSWcTisWfhJh_kg1fKQ",
    "database_url": "https://comicserver-default-rtdb.asia-southeast1.firebasedatabase.app",
}

DEFAULT_CONFIG: dict = {
    "scan_dirs":    [],
    "room_id":      "",   # WebRTC部屋ID（初回生成。LANペアリングでアプリに渡す）
    "port":         8765,
    "host":         "0.0.0.0",
    "upnp_ipv4_open": True,  # UPnPでルーターのIPv4ポートを自動開放（PPPoE等でグローバルIPv4を持つ回線向け）
    "update_check": True,  # 起動時と1日1回、GitHubに新しい版が出ていないか確かめる（送るのは版の問い合わせだけ）
    "report_ipv6": True,  # IPv6直結をアプリに広告する（OFFでWebRTCフォールバックのテストがしやすい）
    "on_close":     "exit",  # ウィンドウ×ボタン押下時: "exit"/"tray"
    "on_minimize":  "minimize",  # 最小化ボタン押下時: "minimize"/"tray"
    "firebase":     {},   # 空＝DEFAULT_FIREBASEを使う。値を入れればそれで上書き
    "stun_servers": ["stun:stun.l.google.com:19302"],
    "turn": {               # 任意: STUNで繋がらない環境用。空のままでもOK
        "url":        "",
        "username":   "",
        "credential": "",
    },
}

def _new_token() -> str:
    """推測不能な認証トークンを生成（URLセーフ・約43文字）。"""
    return secrets.token_urlsafe(32)

def _new_room_id() -> str:
    """WebRTC部屋IDを生成（URLセーフ・約32文字）。"""
    return secrets.token_urlsafe(24)

# ─── TLS 自己署名証明書 ───────────────────────────────────────────────────────
_cert_fingerprint: str = ""   # SHA-256(DER) hex。起動時に ensure_tls_cert() で設定される

def ensure_tls_cert() -> str:
    """自己署名EC証明書が無ければ生成し、SHA-256フィンガープリント(hex)を返す。"""
    global _cert_fingerprint
    if CERT_PATH.exists() and KEY_PATH.exists():
        try:
            cert = load_pem_x509_certificate(CERT_PATH.read_bytes())
            fp = cert.fingerprint(hashes.SHA256()).hex()
            _cert_fingerprint = fp
            return fp
        except Exception:
            pass  # 壊れていれば再生成
    # 新規生成
    key = ec.generate_private_key(ec.SECP256R1())
    # CN に製品名を入れると、Censys/Shodan のような全ネット走査サイトで「このソフトを
    # 動かしている家」の一覧が作れてしまう。アプリは名前ではなく指紋(SHA-256)で照合
    # するので、名前は意味のないランダム文字列でよい。
    # （既にある証明書は作り直さない。作り直すと指紋が変わり、ペアリング済みの端末が
    #   繋がらなくなるため。新しく入れた人から順に効く）
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, secrets.token_hex(8))])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime.now(datetime.timezone.utc))
        .not_valid_after(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3650))
        .sign(key, hashes.SHA256())
    )
    CERT_PATH.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    KEY_PATH.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    fp = cert.fingerprint(hashes.SHA256()).hex()
    _cert_fingerprint = fp
    return fp

# ─── グローバル状態（GUI ↔ API 共有） ─────────────────────────────────────────
_books: dict[str, dict] = {}    # book_id -> {path, title, folder, pages}
_preloading: bool       = False # キャッシュ生成スレッドが走っているか
_config: dict           = {}


class _FileLoggingQueue(queue.Queue):
    """GUIのログ欄へ流すキュー。同じ内容を日時付きでログファイルにも書く。
    GUIのログ欄は再起動で消えるため、「数日後に黙って止まった」類の不具合を後から
    調べられなかった。ファイルは2MBで .1 に回して1世代だけ残す。書けなくても無視する。"""
    _MAX_BYTES = 2 * 1024 * 1024

    def __init__(self, path: Path):
        super().__init__()
        self._path = path
        self._file_lock = threading.Lock()

    def put(self, item, block=True, timeout=None):
        super().put(item, block, timeout)
        self.put_file_only(item)

    def put_file_only(self, item) -> None:
        """ログファイルにだけ書く（GUIのログ欄には出さない）。
        毎分のように出る記録を画面に流すと、肝心な行が流れて読めなくなる。
        後から原因を調べるためだけの記録はこちらへ。"""
        try:
            line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {item}\n"
            with self._file_lock:
                try:
                    if self._path.stat().st_size > self._MAX_BYTES:
                        os.replace(self._path, self._path.with_name(self._path.name + ".1"))
                except FileNotFoundError:
                    pass
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(line)
        except Exception:
            pass


LOG_PATH = _app_dir() / "server.log"
_log_queue: _FileLoggingQueue = _FileLoggingQueue(LOG_PATH)

# 画面のログ欄に残す行数の上限。入れっぱなしで稼働している間ずっと溜まり続けていた
# （ログファイルには全部残るし、「ログを開く」から読める）。
LOG_BOX_LINES = 300

# ─── 読書を最優先にするバックグラウンド一時停止（初回キャッシュが読書を邪魔しない） ──
# 背景のキャッシュ生成（表紙プリロード・本文先読み）が、フォアグラウンドのページ取得と
# 同じディスク／CPU／(RARの)サブプロセスを奪い合うと、初回の大量キャッシュ中は読書が
# 極端に遅くなる。そこで「直近にユーザー操作があった間はバックグラウンドを止め、手が
# 止まった隙にだけ生成を進める」協調方式にして、読書を常に最優先にする。
BG_QUIET_SECONDS    = 2.0       # 直近のユーザー操作からこの秒数はバックグラウンドを休ませる
_last_user_activity = 0.0       # 最後にフォアグラウンド要求が来た時刻（time.monotonic）

def _note_user_activity() -> None:
    """ユーザーの閲覧要求（ページ・表紙・一覧など）が来たことを記録する。
    バックグラウンド側はこれを見て一時停止し、読書を優先させる。
    （モジュール変数への代入はCPythonでアトミックなのでロック不要）"""
    global _last_user_activity
    _last_user_activity = time.monotonic()

def _bg_wait_while_active() -> None:
    """バックグラウンド処理を、直近のユーザー操作が収まるまで待たせる。
    読書中（先読みリクエストが続く間）は生成を完全に止め、ユーザーが手を
    止めた隙にだけ1件ずつ進める。これにより初回でも読書はほぼ妨げられない。"""
    while (time.monotonic() - _last_user_activity) < BG_QUIET_SECONDS:
        time.sleep(0.2)

# 端末登録ノンス（メモリのみ・サーバー再起動でリセット）
_reg_nonces:    dict[str, float]               = {}  # nonce -> expiry (time.time())
_recent_nonces: dict[str, tuple[str, float]]   = {}  # client_ip -> (nonce, expiry)

# ─── ユーティリティ ────────────────────────────────────────────────────────────
def load_config() -> dict:
    if CONFIG_PATH.exists():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, v)
        # 旧版の固定ユーザー名/パスワードは廃止（トークン認証へ一本化）
        cfg.pop("username", None)
        cfg.pop("password", None)
    else:
        cfg = DEFAULT_CONFIG.copy()
    # firebase は空dictがデフォルト（_fb_cfgがDEFAULT_FIREBASEへフォールバックする）
    if "firebase" not in cfg or not isinstance(cfg.get("firebase"), dict):
        cfg["firebase"] = {}
    if "turn" not in cfg:
        cfg["turn"] = DEFAULT_CONFIG["turn"].copy()
    if "stun_servers" not in cfg:
        cfg["stun_servers"] = DEFAULT_CONFIG["stun_servers"].copy()
    # "ask" は廃止。旧設定値をデフォルト実値にマイグレーション
    if cfg.get("on_close")    == "ask": cfg["on_close"]    = "exit"
    if cfg.get("on_minimize") == "ask": cfg["on_minimize"] = "minimize"

    # トークン未設定（新規インストール or 旧版からの移行）なら生成して保存
    changed = False

    # 旧版（単一 token）→ 端末別トークンへのマイグレーション
    if "token" in cfg and "devices" not in cfg:
        old_token = cfg.pop("token")
        cfg["devices"] = {}
        if old_token:
            cfg["devices"]["legacy-device"] = {
                "name":           "移行済み端末（旧トークン）",
                "token":          old_token,
                "status":         "approved",
                "registered_at":  time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
        changed = True

    if "devices" not in cfg:
        cfg["devices"] = {}
        changed = True

    # ブラウザ用デバイス（PCの「ブラウザで開く」専用・常に承認済み）
    if "browser-local" not in cfg["devices"]:
        cfg["devices"]["browser-local"] = {
            "name":          "PC ブラウザ（ローカル）",
            "token":         _new_token(),
            "status":        "approved",
            "registered_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        changed = True

    if not cfg.get("room_id"):
        cfg["room_id"] = _new_room_id()
        changed = True
    if changed:
        save_config(cfg)
    return cfg

def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


# ─── Windows起動時の自動起動（スタートアップフォルダのショートカット） ────────────
# レジストリ(HKCU\Software\Microsoft\Windows\CurrentVersion\Run)ではなく、
# **スタートアップフォルダに置いたショートカット(.lnk)** で実現する。
#
# Runキーを使わない理由:
#   - regeditを開かないと存在を確認できないので、消し忘れても利用者が気づけない
#     （「切ったつもりなのに起動する」状態になりやすい）。
#   - スタートアップフォルダなら実体がただの.lnkで、Explorerで見えて手で消せる。
# （タスクマネージャーの「スタートアップアプリ」タブに出る点はどちらの方式でも同じ）
#
# ただしArcHiveのインストーラー(archive_setup.py / archive_setup.iss)は従来Runキーに
# 登録していた。その値が残ったままだとGUIのチェックと実際の挙動が食い違うので、
# 「有効かどうか」は両方を見て判定し、有効化/解除のどちらでもRunキー側は消す
# （＝GUIを一度でも触れば、以後は.lnk一本に片付く）。
AUTOSTART_SHORTCUT_NAME = "ArcHiveServer.lnk"
AUTOSTART_ARG           = "--autostart"
_LEGACY_RUN_KEY   = r"Software\Microsoft\Windows\CurrentVersion\Run"
_LEGACY_RUN_VALUE = "ArcHiveServer"   # インストーラーが作る値の名前


def autostart_startup_dir() -> Path:
    """ログオン時に中身が実行されるスタートアップフォルダ。
    ARCHIVE_STARTUP_DIRが設定されていればそちらを使う（テスト用の逃がし口）。"""
    override = os.environ.get("ARCHIVE_STARTUP_DIR")
    if override:
        p = Path(override)
        p.mkdir(parents=True, exist_ok=True)
        return p
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise RuntimeError("APPDATA環境変数が取得できませんでした。")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def autostart_shortcut_path() -> Path:
    return autostart_startup_dir() / AUTOSTART_SHORTCUT_NAME


def autostart_is_supported() -> tuple[bool, str]:
    """GUIから設定できるかどうか。できない場合は理由も返す。"""
    if os.name != "nt":
        return False, "Windows以外では自動起動の設定に対応していません。"
    if os.environ.get("ARCHIVE_APP_DIR") or os.environ.get("ARCHIVE_IPC_PORT"):
        # ショートカットは環境変数を引き継げないため、ここで登録しても
        # ログオン時に立ち上がるのは環境変数なしの既定インスタンスになってしまう。
        # 黙って別インスタンスを起動するより、設定できないと明示するほうが安全。
        return False, "環境変数で設定先を変更した別インスタンスのため、ここからは設定できません。"
    return True, ""


def _autostart_launch_target() -> tuple[str, str, str]:
    """(実行ファイル, 引数, 作業ディレクトリ)を返す。"""
    if _is_frozen():
        exe = str(Path(sys.executable).resolve())
        return exe, AUTOSTART_ARG, str(Path(exe).parent)
    # スクリプト実行時。python.exeだとログオンのたびにコンソール窓が出るので
    # 同じ場所にあるpythonw.exeを優先する。
    script = Path(__file__).resolve()
    pyw = Path(sys.executable).resolve().with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else Path(sys.executable).resolve())
    return exe, f'"{script}" {AUTOSTART_ARG}', str(script.parent)


def autostart_describe() -> str:
    """ログ表示用に「何が起動されるか」を1行で返す。"""
    exe, args, _ = _autostart_launch_target()
    return f"{exe} {args}".strip()


def _autostart_legacy_run_exists() -> bool:
    """インストーラーが作ったRunキーの値が残っているか。"""
    if os.name != "nt":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _LEGACY_RUN_KEY) as key:
            winreg.QueryValueEx(key, _LEGACY_RUN_VALUE)
        return True
    except Exception:
        return False


def _autostart_clear_legacy_run() -> bool:
    """Runキーの値を消す。消したらTrue（元から無ければFalse）。"""
    if not _autostart_legacy_run_exists():
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _LEGACY_RUN_KEY, 0,
                            winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, _LEGACY_RUN_VALUE)
        return True
    except Exception:
        return False


def _autostart_shortcut_exists() -> bool:
    try:
        return autostart_shortcut_path().exists()
    except Exception:
        return False


def autostart_is_enabled() -> bool:
    """ショートカットとRunキーのどちらかがあれば「有効」。
    片方だけ見るとGUIの表示が実際の挙動と食い違うため。"""
    return _autostart_shortcut_exists() or _autostart_legacy_run_exists()


# ─── ショートカット(.lnk)の作成/読み取り ──────────────────────────────────────
# 以前はPowerShellを子プロセスとして起動し、WScript.Shell(COM)経由で作っていた。
# しかし「署名の無いexeが powershell.exe を隠しウィンドウで起動し、スタートアップ
# フォルダに .lnk を書き込む」という並びはマルウェアの常駐手口そのものなので、
# セキュリティソフトの振る舞い検知に引っかかる（2026-09-09、Kasperskyがトロイの
# 木馬と判定してアプリを遮断した）。
# そこで、ショートカットの実体を作っているWindows標準のCOMインターフェース
# (IShellLinkW / IPersistFile) を ctypes で直接呼ぶ。子プロセスが増えないので
# 上の並びが発生しない。Inno Setupなど普通のインストーラーと同じAPIである。
# pywin32を入れれば数行で書けるが、配布物を太らせたくないので標準ライブラリだけで済ませる。
_CLSID_SHELL_LINK  = "{00021401-0000-0000-C000-000000000046}"
_IID_ISHELLLINKW   = "{000214F9-0000-0000-C000-000000000046}"
_IID_IPERSISTFILE  = "{0000010B-0000-0000-C000-000000000046}"
_CLSCTX_INPROC_SERVER    = 1
_COINIT_APARTMENTTHREADED = 2
_RPC_E_CHANGED_MODE = -2147417850   # 0x80010106 別モデルで初期化済み
_STGM_READ   = 0
_SW_SHOWNORMAL = 1
_SLGP_RAWPATH  = 4   # 環境変数を展開せず保存されたままのパスを返させる
# IShellLinkW の仮想関数テーブル上の位置（先頭3つはIUnknown）
_VT_RELEASE, _VT_GET_PATH = 2, 3
_VT_SET_DESCRIPTION = 7
_VT_GET_WORKING_DIRECTORY, _VT_SET_WORKING_DIRECTORY = 8, 9
_VT_GET_ARGUMENTS, _VT_SET_ARGUMENTS = 10, 11
_VT_SET_SHOW_CMD, _VT_SET_PATH = 15, 20
# IPersistFile 側（IUnknown 3つ + IPersist 1つの後ろ）
_VT_PF_LOAD, _VT_PF_SAVE = 5, 6
_LNK_PATH_BUF = 1024   # MAX_PATH(260)では足りない長いパスへの保険


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str) -> None:
        super().__init__()
        # 手でバイト列を並べるより、OSに文字列を解釈させたほうが間違いが無い。
        hr = ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(self))
        if hr < 0:
            raise OSError(f"CLSIDFromString({text}) 失敗 (0x{hr & 0xFFFFFFFF:08X})")


def _com_method(ptr, index: int, *argtypes):
    """COMポインタの仮想関数テーブルからindex番目のメソッドを取り出す。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    func = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[index]
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(func)


def _com_check(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(f"{what} 失敗 (0x{hr & 0xFFFFFFFF:08X})")


@contextlib.contextmanager
def _shell_link():
    """COMを初期化してIShellLinkWを1つ作る。後始末までまとめて面倒を見る。"""
    ole32 = ctypes.windll.ole32
    hr = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
    # 別のモデルで初期化済みなら、そのまま使わせてもらう（解放もしない）。
    owned = hr != _RPC_E_CHANGED_MODE
    if hr < 0 and hr != _RPC_E_CHANGED_MODE:
        raise OSError(f"CoInitializeEx 失敗 (0x{hr & 0xFFFFFFFF:08X})")
    ptr = ctypes.c_void_p()
    try:
        _com_check(ole32.CoCreateInstance(
            ctypes.byref(_GUID(_CLSID_SHELL_LINK)), None, _CLSCTX_INPROC_SERVER,
            ctypes.byref(_GUID(_IID_ISHELLLINKW)), ctypes.byref(ptr)),
            "CoCreateInstance(ShellLink)")
        yield ptr
    finally:
        if ptr:
            _com_method(ptr, _VT_RELEASE)(ptr)
        if owned:
            ole32.CoUninitialize()


@contextlib.contextmanager
def _persist_file(ptr):
    """IShellLinkWから読み書き用のIPersistFileを取り出す。"""
    pf = ctypes.c_void_p()
    _com_check(_com_method(ptr, 0, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))(
        ptr, ctypes.byref(_GUID(_IID_IPERSISTFILE)), ctypes.byref(pf)),
        "QueryInterface(IPersistFile)")
    try:
        yield pf
    finally:
        _com_method(pf, _VT_RELEASE)(pf)


def _lnk_create(lnk: Path, target: str, args: str, workdir: str, description: str = "") -> None:
    """ショートカットを作る（既にあれば上書き）。失敗時はOSErrorを投げる。"""
    lnk.parent.mkdir(parents=True, exist_ok=True)
    W = ctypes.c_wchar_p
    with _shell_link() as p:
        _com_check(_com_method(p, _VT_SET_PATH, W)(p, target), "SetPath")
        _com_check(_com_method(p, _VT_SET_ARGUMENTS, W)(p, args), "SetArguments")
        _com_check(_com_method(p, _VT_SET_WORKING_DIRECTORY, W)(p, workdir), "SetWorkingDirectory")
        if description:
            _com_check(_com_method(p, _VT_SET_DESCRIPTION, W)(p, description), "SetDescription")
        _com_check(_com_method(p, _VT_SET_SHOW_CMD, ctypes.c_int)(p, _SW_SHOWNORMAL), "SetShowCmd")
        with _persist_file(p) as pf:
            _com_check(_com_method(pf, _VT_PF_SAVE, W, ctypes.c_int)(pf, str(lnk), 1),
                       "IPersistFile::Save")


def _lnk_read(lnk: Path) -> "tuple[str, str, str] | None":
    """既存ショートカットの (リンク先, 引数, 作業フォルダ) を読む。読めなければNone。"""
    if not lnk.exists():
        return None
    try:
        with _shell_link() as p:
            with _persist_file(p) as pf:
                _com_check(_com_method(pf, _VT_PF_LOAD, ctypes.c_wchar_p, ctypes.c_uint)(
                    pf, str(lnk), _STGM_READ), "IPersistFile::Load")
            buf = ctypes.create_unicode_buffer(_LNK_PATH_BUF)
            # 第3引数のWIN32_FIND_DATAWは省略可(NULL)。
            _com_check(_com_method(p, _VT_GET_PATH, ctypes.POINTER(ctypes.c_wchar),
                                   ctypes.c_int, ctypes.c_void_p, ctypes.c_uint)(
                p, buf, _LNK_PATH_BUF, None, _SLGP_RAWPATH), "GetPath")
            target = buf.value
            _com_check(_com_method(p, _VT_GET_ARGUMENTS,
                                   ctypes.POINTER(ctypes.c_wchar), ctypes.c_int)(
                p, buf, _LNK_PATH_BUF), "GetArguments")
            args = buf.value
            _com_check(_com_method(p, _VT_GET_WORKING_DIRECTORY,
                                   ctypes.POINTER(ctypes.c_wchar), ctypes.c_int)(
                p, buf, _LNK_PATH_BUF), "GetWorkingDirectory")
            return target, args, buf.value
    except OSError:
        return None


def autostart_enable() -> tuple[Path, bool]:
    """スタートアップフォルダにショートカットを作る（既存があれば作り直す）。
    戻り値は (作ったショートカット, 旧Runキーを消したか)。"""
    lnk = autostart_shortcut_path()
    exe, args, workdir = _autostart_launch_target()
    try:
        _lnk_create(lnk, exe, args, workdir,
                    "ArcHive Server をWindows起動時に自動で開始します")
    except OSError as e:
        raise RuntimeError(f"ショートカットを作成できませんでした。({e})") from e
    if not lnk.exists():
        raise RuntimeError("ショートカットを作成できませんでした。")
    # 二重に登録されたままにしない（Runキーとショートカットの両建てを避ける）
    return lnk, _autostart_clear_legacy_run()


def _autostart_read_shortcut() -> "tuple[str, str, str] | None":
    """既存ショートカットの (リンク先, 引数, 作業フォルダ) を読む。読めなければNone。"""
    return _lnk_read(autostart_shortcut_path())


def _autostart_norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)) if path else ""


def autostart_repair_if_stale() -> bool:
    """自動起動が有効なのに向き先がずれていたらショートカットを作り直す。直したらTrue。

    .lnkは絶対パスを持つので、インストール後にフォルダごと移動されると自動起動は
    **黙って**壊れる（ログオンしても何も起動せず、エラーも出ない）。
    判定にWorkingDirectory(=アプリのフォルダ)を使うのは、スクリプト実行時の
    TargetPathがアプリ外のpythonw.exeで、フォルダを移動しても変わらないため。
    引数まで見るのは、sys.frozenを見ていた頃のexe版が「スクリプト実行」と誤認して、
    存在しない.pyのパスを引数に書き込んだショートカットを作っていたため。
    リンク先と作業フォルダは合っているので、引数を見ないと直しにいけない。
    見るのは.lnkだけで旧Runキーは対象にしない（あちらは作り直さず消す側）。
    """
    if not _autostart_shortcut_exists() or not autostart_is_supported()[0]:
        return False
    cur = _autostart_read_shortcut()
    if cur is None:
        return False
    exe, args, workdir = _autostart_launch_target()
    if (_autostart_norm(cur[0]) == _autostart_norm(exe)
            and cur[1] == args
            and _autostart_norm(cur[2]) == _autostart_norm(workdir)):
        return False
    try:
        autostart_enable()
    except (OSError, RuntimeError):
        return False
    return True


def autostart_disable() -> bool:
    """ショートカットを削除する（無ければ何もしない）。
    戻り値は旧Runキーも消したかどうか。"""
    autostart_shortcut_path().unlink(missing_ok=True)
    return _autostart_clear_legacy_run()


def autostart_open_folder() -> None:
    """スタートアップフォルダをExplorerで開く（登録された実体を目で確認するため）。"""
    d = autostart_startup_dir()
    d.mkdir(parents=True, exist_ok=True)
    os.startfile(str(d))   # type: ignore[attr-defined]


# RARページ展開の同時実行数。unrar.exeの子プロセス起動が競合しないよう絞る。
# 2は絞りすぎだった: 総スラッシングは減るが1件あたりの待ちが伸び、行列の後ろに
# 並んだフィルムストリップのサムネがクライアント側10秒タイムアウトに達して
# ブロークン表示になる頻度が上がっていた。4なら競合を抑えつつ待ち行列も短い。
_rar_extract_sem = threading.Semaphore(4)

# ─── PDF/EPUB(fitz) のドキュメントハンドル使い回し ────────────────────────────
# read_raw_image は fitz 経路で1ページ毎に pymupdf.open() を呼び直していた。
# EPUB はリフロー型なので開く度に全文レイアウトが走り、これが効いてくる。
# 実測（転スラ第20巻.epub / 546ページ）:
#   毎回open  0.25秒/枚   ハンドル使い回し  0.09秒/枚（約3倍速）
#   巻頭ジャンプ相当の20並列: RAR 1.27秒 に対し EPUB は 5.02秒
# pymupdf.Document はスレッドセーフではないため1ドキュメント1ロックで直列化する
# （GILがある以上レンダリング自体はどのみち並列化しない）。
FITZ_CACHE_MAX   = 4
_fitz_cache      = OrderedDict()      # str(path) -> (doc, lock)
_fitz_cache_lock = threading.Lock()

@contextlib.contextmanager
def fitz_doc(path: Path):
    """開いた fitz ドキュメントを使い回して貸し出す（1度に1スレッドだけ使う）。"""
    key = str(path)
    with _fitz_cache_lock:
        ent = _fitz_cache.get(key)
        if ent is None:
            ent = (pymupdf.open(key), threading.Lock())
            _fitz_cache[key] = ent
            # 溢れた分はキャッシュから外すだけにする。使用中のスレッドが参照を
            # 持っている間は生き残り、最後の参照が消えた時点で解放される
            # （使用中に close() すると落ちるため明示クローズはしない）。
            while len(_fitz_cache) > FITZ_CACHE_MAX:
                _fitz_cache.popitem(last=False)
        else:
            _fitz_cache.move_to_end(key)
    doc, lock = ent
    with lock:
        yield doc

def _fitz_cache_clear() -> None:
    """書庫の再スキャン時など、開きっぱなしのハンドルを手放したい時に呼ぶ。"""
    with _fitz_cache_lock:
        _fitz_cache.clear()

def natural_key(s: str) -> list:
    """'第99巻' → ['第', 99, '巻'] のように数字を整数化して自然順ソートに使う"""
    return [int(c) if c.isdigit() else c.lower()
            for c in re.split(r'(\d+)', s)]

def book_id(path: Path) -> str:
    return hashlib.md5(str(path).encode("utf-8")).hexdigest()[:12]

def open_archive(path: Path):
    if path.suffix.lower() in ('.rar', '.cbr'):
        if not UNRAR_AVAILABLE:
            raise RuntimeError(
                "RAR ファイルの読み込みには WinRAR が必要です。\n"
                f"インストールされていないか、場所が異なります: {UNRAR_PATH}"
            )
        return rarfile.RarFile(path, 'r')
    return zipfile.ZipFile(path, 'r')

def get_page_list(path: Path) -> list[str]:
    """アーカイブ内の画像ファイル名（またはPDFページ番号・画像直置きフォルダのファイル名）一覧を返す"""
    if path.is_dir():
        # 画像直置きフォルダ: 直下の画像を自然順で並べる
        return sorted((c.name for c in path.iterdir()
                       if c.is_file() and c.suffix.lower() in IMAGE_EXT),
                      key=natural_key)
    if path.suffix.lower() in FITZ_EXT:
        with fitz_doc(path) as doc:
            return [str(i) for i in range(len(doc))]
    with open_archive(path) as af:
        return sorted(f for f in af.namelist()
                      if Path(f).suffix.lower() in IMAGE_EXT)

def read_raw_image(path: Path, page_id: str) -> bytes:
    """指定ページの画像データを bytes で返す"""
    if path.is_dir():
        return (path / page_id).read_bytes()
    if path.suffix.lower() in FITZ_EXT:
        # ハンドルを使い回す（EPUBは開く度に全文レイアウトが走るため効果が大きい）。
        with fitz_doc(path) as doc:
            pix = doc[int(page_id)].get_pixmap(matrix=pymupdf.Matrix(2, 2))
            return pix.tobytes("jpeg")
    is_rar = path.suffix.lower() in ('.rar', '.cbr')
    if is_rar:
        # RARはページ1枚読むだけでも unrar.exe を子プロセスで起動する（ZIPと違い
        # 純Python完結ではない）。キャッシュが冷えた状態（巻頭ジャンプ直後など）で
        # 本編・先読み・フィルムストリップのサムネが同時多発的に同じ大きなRARへ
        # アクセスすると、プロセス起動とディスクI/Oが競合して個々の応答が
        # 数十秒単位まで悪化することがあった。同時展開数を絞って直列化寄りにし、
        # 1本あたりの応答は遅くとも全体の破綻を防ぐ。
        with _rar_extract_sem:
            with open_archive(path) as af:
                with af.open(page_id) as f:
                    return f.read()
    with open_archive(path) as af:
        with af.open(page_id) as f:
            return f.read()

def resize_jpeg(data: bytes, max_side: int = PAGE_MAX, quality: int = 85) -> bytes:
    img = Image.open(io.BytesIO(data)).convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        r = max_side / max(w, h)
        img = img.resize((int(w * r), int(h * r)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()

def thumb_jpeg(data: bytes, max_w: int, quality: int = 78) -> bytes:
    """幅を基準に縮小した小さいJPEGを返す（アプリのフィルムストリップ用）。

    ページ本体と違い「横幅」を揃えたいので max_side ではなく幅で合わせる。
    JPEG は draft() で 1/2〜1/8 デコードできるため、原寸を完全に展開せずに済む。
    """
    img = Image.open(io.BytesIO(data))
    try:
        img.draft("RGB", (max_w, max_w))   # JPEG以外では何もしない
    except Exception:
        pass
    img = img.convert("RGB")
    w, h = img.size
    if w > max_w:
        img = img.resize((max_w, max(1, round(h * max_w / w))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()

def scan_books(dirs: list[str]) -> int:
    global _books
    _books = {}
    _fitz_cache_clear()   # 開きっぱなしのPDF/EPUBハンドルを手放す（差し替え対応）
    scan_roots = [Path(d) for d in dirs if Path(d).exists()]

    # スキャンフォルダが2つ以上のときは、各ルートをトップ階層のフォルダとして見せる。
    # （ルート1個のときは従来どおりルート直下をそのまま本棚に並べる）
    multi = len(scan_roots) >= 2
    root_labels: dict[Path, str] = {}
    if multi:
        used: set[str] = set()
        for root in scan_roots:
            base = root.name or str(root).replace("\\", "/").rstrip("/") or "(root)"
            label, i = base, 2
            while label in used:          # 別ドライブの同名フォルダ等は連番で区別
                label = f"{base} ({i})"; i += 1
            used.add(label)
            root_labels[root] = label

    def _rel(root: Path, target: Path) -> str:
        """スキャンルートからの相対フォルダパス（"." / "作品A" / "ジャンル1/作品A"）。
        複数ルート時は先頭にルートのラベルを付ける。"""
        sub = target.relative_to(root).parent.as_posix()
        if not multi:
            return sub
        label = root_labels[root]
        return label if sub == "." else f"{label}/{sub}"

    for root in scan_roots:
        img_dir_counts: dict[Path, int] = {}  # 画像が直置きされたフォルダ -> 直下の画像枚数
        for f in sorted(root.rglob("*"), key=lambda p: [natural_key(x) for x in p.parts]):
            suf = f.suffix.lower()
            if suf in ARCHIVE_EXT:
                bid = book_id(f)
                _books[bid] = {"path": f, "title": f.stem, "rel": _rel(root, f)}
            elif suf in IMAGE_EXT:
                img_dir_counts[f.parent] = img_dir_counts.get(f.parent, 0) + 1
        # アーカイブ化されておらず画像が直置きされたフォルダを1冊の本として登録
        for d, cnt in img_dir_counts.items():
            if cnt < MIN_FOLDER_IMAGES:
                continue   # 表紙画像など数枚だけのフォルダは本扱いしない
            bid = book_id(d)
            _books[bid] = {"path": d, "title": d.name, "rel": _rel(root, d)}
    return len(_books)

def _book_key(bid: str) -> str:
    """本の中身が入れ替わったかを見分ける鍵。'更新日時:サイズ' を返す。読めなければ空。

    book_id() は md5(パス) なので、同じ場所のファイルを差し替えてもIDは変わらない。
    鍵を持たずに「取れなかった」だけを覚えると、差し替えて直した本を永久に
    飛ばし続けることになる。
    画像を直置きしたフォルダの本は、フォルダ自身の更新日時と中の画像の枚数を鍵にする
    （フォルダの更新日時は、中のファイルを足した/消した/名前を変えた時に動く）。"""
    info = _books.get(bid)
    if not info:
        return ""
    p = info.get("path")
    try:
        if p.is_dir():
            n = sum(1 for e in p.iterdir()
                    if e.suffix.lower() in IMAGE_EXT and e.is_file())
            return f"{p.stat().st_mtime}:d{n}"
        st = p.stat()
        return f"{st.st_mtime}:{st.st_size}"
    except OSError:
        return ""

def _load_cover_failed() -> dict:
    """前回表紙が取れなかった本の控えを読む。壊れていれば空として扱う。"""
    if not COVER_FAILED_PATH.exists():
        return {}
    try:
        data = json.loads(COVER_FAILED_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _save_cover_failed(failed: dict) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        COVER_FAILED_PATH.write_text(json.dumps(failed), encoding="utf-8")
    except OSError:
        pass   # 控えが書けないだけなら、次回また取り直しを試すだけで済む

def _preload_covers_bg(book_ids: list[str]) -> None:
    """全表紙をディスクにキャッシュ保存。既存ファイルはスキップして途中再開できる。"""
    global _preloading
    total = len(book_ids)
    # ディレクトリを一括スキャンして set を作る（ファイルごとの exists() × N を避ける）
    cached_ids = {p.stem for p in CACHE_DIR.glob("*.jpg")} if CACHE_DIR.exists() else set()
    # 「jpgが在るか」だけを見ると、表紙が取り出せない本（壊れた書庫、unrar無し、
    # 画像が無い書庫、1ページ目が壊れたPDF）を起動ごとに開き直すことになる。
    # 前回取れなかった本は、中身が変わっていない限り飛ばす。
    failed_before = _load_cover_failed()
    uncached: list[str] = []
    keep_failed: dict[str, str] = {}
    for bid in book_ids:
        if bid in cached_ids:
            continue
        key = _book_key(bid)
        if key and failed_before.get(bid) == key:
            keep_failed[bid] = key   # 前回取れず、中身も変わっていない
        else:
            uncached.append(bid)
    # ライブラリから消えた本と、別の道で表紙が取れた本は keep_failed に入らないので
    # 控えから自然に落ちる（自己掃除）。
    skipped = total - len(uncached) - len(keep_failed)
    if skipped:
        _log_queue.put(f"[キャッシュ] {skipped} 冊はキャッシュ済み（スキップ）")
    if keep_failed:
        _log_queue.put(f"[キャッシュ] {len(keep_failed)} 冊は前回表紙が取れなかったまま"
                       "（スキップ。本を入れ替えれば取り直します）")
    new_failed: dict[str, str] = {}
    done = total - len(uncached)
    try:
        for bid in uncached:
            _bg_wait_while_active()   # 読書中は表紙生成を止めて読書を優先する
            info = _books.get(bid)
            if not info:
                done += 1
                continue
            saved = False
            try:
                if "pages" not in info:
                    info["pages"] = get_page_list(info["path"])
                if info["pages"]:
                    data = read_raw_image(info["path"], info["pages"][0])
                    img  = Image.open(io.BytesIO(data)).convert("RGB")
                    img.thumbnail((COVER_W, COVER_H), Image.LANCZOS)
                    buf  = io.BytesIO()
                    img.save(buf, "JPEG", quality=80)
                    _cover_put(bid, buf.getvalue())
                    saved = True
            except Exception:
                pass
            if not saved:
                key = _book_key(bid)
                if key:
                    new_failed[bid] = key
            done += 1
            if done % 100 == 0 or done == total:
                _log_queue.put_file_only(f"[キャッシュ] {done}/{total} 冊完了")
        if new_failed:
            ids = sorted(new_failed)
            more = f" ほか{len(ids) - 20}冊" if len(ids) > 20 else ""
            _log_queue.put_file_only(f"[キャッシュ] {len(ids)} 冊は表紙が取れなかった"
                                     f"（本ID: {' '.join(ids[:20])}{more}）")
        _save_cover_failed({**keep_failed, **new_failed})
        _log_queue.put(f"[キャッシュ] 完了 ({CACHE_DIR})")
    finally:
        _preloading = False

def start_preload() -> None:
    global _preloading
    if _preloading:
        _log_queue.put("[キャッシュ] 生成は既に実行中です（スキップ）")
        return
    _preloading = True
    threading.Thread(
        target=_preload_covers_bg, args=(list(_books.keys()),), daemon=True
    ).start()

def _cover_path(bid: str) -> Path:
    return CACHE_DIR / f"{bid}.jpg"

# 表紙を端末・ブラウザが聞き直さずに使ってよい期間（30日）。
# 付けていなかった頃は、アプリ(flutter_cache_manager)が既定の7日で期限切れと見なし、
# 7日ごとに全表紙を裏で取り直していた（NASのように遅いCPUだと、まだ持っていない
# 表紙の取得と取り合いになる）。期限が切れた後も ETag で聞き直すので、変わって
# いなければ 304（中身なし）で済む。private はトンネル等の共有キャッシュに
# 載せないため。取れなかった時のグレー画像（_placeholder_jpeg）には付けない。
_COVER_MAX_AGE = 30 * 24 * 3600


def _cover_response(data: bytes, request: Request) -> Response:
    """表紙のJPEGを有効期限と ETag 付きで返す。端末が同じ物を持っていれば 304。"""
    etag = '"' + hashlib.md5(data).hexdigest() + '"'
    headers = {"ETag": etag, "Cache-Control": f"private, max-age={_COVER_MAX_AGE}"}
    sent = request.headers.get("if-none-match", "")
    if sent:
        tags = [t.strip().removeprefix("W/") for t in sent.split(",")]
        if etag in tags or "*" in tags:
            return Response(status_code=304, headers=headers)
    return Response(data, media_type="image/jpeg", headers=headers)


def _cover_get(bid: str) -> bytes | None:
    p = _cover_path(bid)
    return p.read_bytes() if p.exists() else None

def _cover_put(bid: str, data: bytes) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cover_path(bid).write_bytes(data)

# ─── 本文ページのディスクキャッシュ ───────────────────────────────────────────
THUMB_W_MAX = 480   # ?w= で要求できる最大幅。これを超える指定は通常ページとして扱う

def _page_cache_path(bid: str, n: int, w: int = 0) -> Path:
    # PAGE_MAX を含めることでリサイズ設定を変えた時に古いキャッシュと混ざらない
    if w > 0:
        return PAGE_CACHE_DIR / f"{bid}_{n}_w{w}.jpg"
    return PAGE_CACHE_DIR / f"{bid}_{n}_{PAGE_MAX}.jpg"

def _page_thumb_bytes(bid: str, info: dict, n: int, w: int) -> bytes:
    """幅 w のサムネイルを返す（ディスクキャッシュ付き）。

    通常サイズのキャッシュが既にあればそれを元に縮小する（書庫を開かずに済む）。
    """
    tp = _page_cache_path(bid, n, w)
    if tp.exists():
        try:
            return tp.read_bytes()
        except OSError:
            pass
    src = _page_cache_path(bid, n)
    data = None
    if src.exists():
        try:
            data = src.read_bytes()
        except OSError:
            data = None
    if data is None:
        data = read_raw_image(info["path"], info["pages"][n])
    jpeg = thumb_jpeg(data, w)
    _page_cache_put(tp, jpeg)
    return jpeg

_page_cache_writes = 0  # 数百回に1回だけ掃除するためのカウンタ

def _page_cache_put(path: Path, data: bytes) -> None:
    """一時ファイル→アトミック rename で保存（同時アクセスでの破損・競合を回避）。"""
    global _page_cache_writes
    PAGE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    _page_cache_writes += 1
    if _page_cache_writes % 200 == 0:
        _trim_page_cache()

CACHE_KEEP_FRONT = 10   # 各本の巻頭Nページは最後まで残す

def _cache_page_no(p: Path) -> int:
    """キャッシュ名 {bid}_{n}_1800.jpg / {bid}_{n}_w{幅}.jpg からページ番号を取り出す。"""
    try:
        return int(p.name.split("_")[1])
    except (IndexError, ValueError):
        return 10 ** 9   # 解析不能なものは「巻頭ではない」扱い

def _trim_page_cache() -> None:
    """キャッシュ数が上限を超えたら、更新時刻の古いファイルから削除する。

    ただし単純な mtime 順だと巻頭ページばかりが消える。_warm_book_cache が
    ページ0から昇順に書くため、巻頭は常にその本で最も古いファイルになるため。
    （実測: ある本のキャッシュがページ13〜502だけ残り、0〜12が消滅していた）
    巻頭へジャンプした時だけ極端に遅くなる原因なので、巻頭 CACHE_KEEP_FRONT
    ページは他に消せるものが尽きるまで残す。
    """
    try:
        files = sorted(
            PAGE_CACHE_DIR.glob("*.jpg"),
            key=lambda p: (_cache_page_no(p) < CACHE_KEEP_FRONT, p.stat().st_mtime),
        )
        for p in files[: max(0, len(files) - PAGE_CACHE_MAX)]:
            try:
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass

# ─── 本文ページのバックグラウンド先読み（本を開いた瞬間に全ページを温める） ───
WARM_MAX_CONCURRENT = 2          # 同時に温める本の最大数（CPU占有を防ぐ）
_warming: set[str]    = set()    # 現在温め中の book_id
_warming_lock         = threading.Lock()

def _warm_book_cache(bid: str) -> None:
    """書庫を1回だけ開き、未キャッシュのページだけを順に生成・保存する（既存はスキップ）。"""
    try:
        info = _books.get(bid)
        if not info:
            return
        if "pages" not in info:
            info["pages"] = get_page_list(info["path"])
        path  = info["path"]
        pages = info["pages"]
        is_fitz = (not path.is_dir()) and path.suffix.lower() in FITZ_EXT
        is_dir = path.is_dir()
        # fitz は共有ハンドル(fitz_doc)を1ページずつ借りる。専用に開き直すと
        # EPUBの全文レイアウトを二重に持つことになる上、読書中のリクエストと
        # 別ハンドルで競合してCPUを食い合うため。ロックは1ページ分しか握らない。
        af = None if (is_fitz or is_dir) else open_archive(path)
        try:
            for n, page_id in enumerate(pages):
                cp = _page_cache_path(bid, n)
                if cp.exists():
                    continue   # オンデマンドや前回温めで既に生成済み
                _bg_wait_while_active()   # 読書中は先読みを止めて、要求中のページを優先する
                try:
                    if is_fitz:
                        with fitz_doc(path) as doc:
                            pix = doc[int(page_id)].get_pixmap(matrix=pymupdf.Matrix(2, 2))
                            raw = pix.tobytes("jpeg")
                    elif is_dir:
                        raw = (path / page_id).read_bytes()
                    else:
                        with af.open(page_id) as f:
                            raw = f.read()
                    _page_cache_put(cp, resize_jpeg(raw))
                except Exception:
                    pass   # 1ページ失敗しても続行
        finally:
            if af is not None:
                af.close()
        _log_queue.put_file_only(
            f"[キャッシュ] 本文先読み完了: {info.get('title','')[:30]} ({len(pages)}p)")
    finally:
        with _warming_lock:
            _warming.discard(bid)

def start_warm(bid: str) -> None:
    """本を開いた合図でバックグラウンド先読みを開始（多重起動・過負荷を防ぐ）。"""
    with _warming_lock:
        if bid in _warming or len(_warming) >= WARM_MAX_CONCURRENT:
            return
        _warming.add(bid)
    threading.Thread(target=_warm_book_cache, args=(bid,), daemon=True).start()

# ─── LAN自動発見（UDPブロードキャスト応答） ──────────────────────────────────
# アプリが LAN にブロードキャストした探索パケットに、このサーバーの接続情報を返す。
# TCPポート（変更可）とは独立した固定UDPポートで待つので、ポートを変えても発見できる。
DISCOVERY_PORT     = 8770
DISCOVERY_PROBE    = b"COMICSERVER_DISCOVER"
_discovery_started = False

def get_global_ipv6() -> str:
    """アプリへ広告するグローバルIPv6を返す（設定でOFFなら常に空文字）。
    実アドレスの検出自体は _detect_global_ipv6() が行う。LAN/外部の判定
    （_conn_type）はこの広告トグルの影響を受けてはいけないので、そちらは
    _detect_global_ipv6() を直接呼ぶこと。"""
    if not _config.get("report_ipv6", True) or _support_state.get("blocked"):
        return ""
    return _detect_global_ipv6()

def _detect_global_ipv6() -> str:
    """インターネットへ出る際のグローバルIPv6を実際に検出する（無ければ空文字）。
    getsockname()はOSのプライバシー拡張で一時アドレス(数時間で失効・ローテーション)を
    返すことが多いため、同じNIC・同じ/64内にPublic(安定)アドレスがあればそちらを優先する
    （PCにWi-Fi/有線など複数NICがあり、それぞれが別アドレスを持つ場合があるため、
    getsockname()が属するインターフェースのブロック内に限定して探す）。
    """
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        s.connect(("2001:4860:4860::8888", 80))   # 実際には送信しない（経路確認のみ）
        ip = s.getsockname()[0]
        s.close()
        if not ip or ip.startswith("fe80") or ip == "::1":
            return ""
        ip = ip.split("%")[0]
        prefix = ip.split(":")[:4]
        try:
            out = subprocess.run(
                ["netsh", "interface", "ipv6", "show", "address"],
                capture_output=True, text=True, timeout=3,
                encoding="utf-8", errors="replace",
                # GUIアプリからnetshを呼ぶとコンソール窓が一瞬チラつくため抑制（Windows専用）。
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout
            for block in out.split("\n\n"):
                public_addr = None
                contains_ip = False
                for line in block.splitlines():
                    cols = line.split()
                    if len(cols) == 5 and cols[0] in ("Public", "Temporary"):
                        addr = cols[4].split("%")[0]
                        if cols[0] == "Public" and addr.split(":")[:4] == prefix:
                            public_addr = addr
                        if addr == ip:
                            contains_ip = True
                if contains_ip and public_addr:
                    return public_addr
        except Exception:
            pass
        return ip
    except OSError:
        pass
    return ""

def _connection_info(requester_ip: str = "") -> dict:
    """LAN発見応答・接続情報。端末登録用ノンスを発行する（共有トークンは渡さない）。"""
    # 同一IPからの3連続探索パケットには同じノンスを返す（同一セッション）
    if requester_ip:
        cached = _recent_nonces.get(requester_ip)
        if cached:
            nonce, expiry = cached
            if time.time() < expiry and nonce in _reg_nonces:
                return {
                    "service": "comicserver", "name": socket.gethostname(),
                    "room_id": _config.get("room_id", ""),
                    "host": get_local_ip(), "port": int(_config.get("port", 8765)),
                    "ipv6": get_global_ipv6(), "ipv4_global": _external_ipv4,
                    "ipv4_port": _external_ipv4_port,
                    "reg_nonce": nonce,
                    "cert_fingerprint": _cert_fingerprint,
                }
    nonce = secrets.token_urlsafe(16)
    _reg_nonces[nonce] = time.time() + 300  # 5分有効
    if requester_ip:
        _recent_nonces[requester_ip] = (nonce, time.time() + 60)
    # 期限切れノンスを掃除
    now = time.time()
    for k in [k for k, v in _reg_nonces.items() if v < now]:
        del _reg_nonces[k]
    return {
        "service": "comicserver", "name": socket.gethostname(),
        "room_id": _config.get("room_id", ""),
        "host": get_local_ip(), "port": int(_config.get("port", 8765)),
        "ipv6": get_global_ipv6(), "ipv4_global": _external_ipv4,
        "ipv4_port": _external_ipv4_port,
        "reg_nonce": nonce,
        "cert_fingerprint": _cert_fingerprint,
    }

def _discovery_responder() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("", DISCOVERY_PORT))
    except OSError as e:
        _log_queue.put(f"[発見] UDP {DISCOVERY_PORT} を確保できません: {e}")
        return
    _log_queue.put_file_only(f"[発見] LAN自動発見を待機中（UDP {DISCOVERY_PORT}）")
    while True:
        try:
            data, addr = sock.recvfrom(1024)
        except OSError:
            break
        if data.strip() != DISCOVERY_PROBE:
            continue
        # 応答には部屋IDと登録用ノンスが入る。PCがグローバルアドレスを直接持つ回線や
        # DMZ設定だとインターネットから問い合わせが届いてしまうので、LANの外
        # （グローバルアドレス）からの問い合わせには答えない。小さな問い合わせに大きな
        # 応答を返す性質があり、送信元を偽った反射攻撃の踏み台にもなりうる。
        try:
            if ipaddress.ip_address(addr[0]).is_global:
                continue
        except ValueError:
            continue
        try:
            sock.sendto(json.dumps(_connection_info(addr[0])).encode("utf-8"), addr)
        except OSError:
            pass

def start_discovery_responder() -> None:
    """発見応答スレッドを起動（多重起動防止）。サーバー再起動後も生かしたまま。"""
    global _discovery_started
    if _discovery_started:
        return
    _discovery_started = True
    threading.Thread(target=_discovery_responder, daemon=True).start()

def _placeholder_jpeg() -> bytes:
    """表紙取得失敗時に返すグレーのダミー画像"""
    img = Image.new("RGB", (COVER_W, COVER_H), color=(49, 50, 68))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=70)
    return buf.getvalue()

_cover_errors: set[str] = set()  # 同じエラーを1回だけログに出すため

def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()

# ─── FastAPI アプリ ────────────────────────────────────────────────────────────
api       = FastAPI(title="MangaServer", docs_url=None, redoc_url=None, openapi_url=None)


# 安全装置の状態（_evaluate_support が作る）。blocked=True の間は外部からの直接接続を止める。
_support_state: dict = {"blocked": False, "reason": "", "days_left": None, "deadline": "", "message": ""}


def _is_outside_lan(host: str) -> bool:
    """接続元がLANの外（グローバルアドレス）か。IPv4射影IPv6(::ffff:a.b.c.d)はIPv4として見る。"""
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global


def _ipv6_direct_blocked(host: str) -> bool:
    """「IPv6アドレスを端末に知らせる」を切っている間、LANの外からIPv6で届いた直結を断つか。

    知らせるのをやめても待ち受けは続くので、一度アドレスを覚えたアプリはそのまま
    IPv6で繋がってしまう。設定の説明は「切ると外からの接続はIPv4(UPnP)経由か
    P2Pフォールバックだけになります」と言っているのに、実際はIPv6で繋がり続けていた
    （IPv4だけの試験ができない）。アプリ側も知らせなくなった道を忘れるように直すが、
    既に配ってある版でも説明どおりになるよう、ここでも断る。

    IPv4射影IPv6(::ffff:a.b.c.d)はIPv4として届いたものなので断らない。
    """
    if _config.get("report_ipv6", True):
        return False
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    return isinstance(ip, ipaddress.IPv6Address) and not ip.ipv4_mapped


class _DirectBlockMiddleware:
    """LANの外から直接届いたHTTPを、理由があるときだけ断る。WebRTC経由（プロセス内で
    処理）、LAN内、127.0.0.1（Cloudflareトンネル等）は通す。

    断る理由と番号（上から順に見る）:
      - 安全装置が働いている間は403。ポート開放とアドレスの広告は監視スレッドが
        止めるが、IPv6はルーターの設定次第で直接届いてしまうので、ここでも断る。
      - 「IPv6を知らせる」を切っている間、IPv6で届いたものは503
        （_ipv6_direct_blocked）。403にしないのは、403が認証や安全装置と紛れる
        ため。503なら経路が死んだと見てアプリが次の候補へ進む。IPv4で届いたもの
        とP2Pはそのまま通る。
    """
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            client = scope.get("client")
            if client and _is_outside_lan(str(client[0])):
                status = 0
                body = b""
                if _support_state.get("blocked"):
                    status = 403
                    body = b'{"error":"direct access is disabled on this server version"}'
                elif _ipv6_direct_blocked(str(client[0])):
                    status = 503
                    body = b'{"error":"IPv6 direct access is turned off"}'
                if status:
                    await send({"type": "http.response.start", "status": status,
                                "headers": [(b"content-type", b"application/json"),
                                            (b"content-length", str(len(body)).encode()),
                                            (b"connection", b"close")]})
                    await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


api.add_middleware(_DirectBlockMiddleware)

def _extract_token(authorization: str | None) -> str:
    """Authorization ヘッダからトークンを取り出す（2方式に対応）。
    - `Bearer <token>`           : アプリが送る形式
    - `Basic base64(任意:token)` : ブラウザ内蔵ビューワーのBasic認証ダイアログ用。
      ユーザー名は無視し、パスワード部をトークンとして扱う。
    """
    if not authorization:
        return ""
    scheme, _, value = authorization.partition(" ")
    scheme = scheme.lower()
    if scheme == "bearer":
        return value.strip()
    if scheme == "basic":
        try:
            decoded = base64.b64decode(value.strip()).decode("utf-8", "replace")
        except Exception:
            return ""
        return decoded.partition(":")[2]   # password 部
    return ""

def _browser_token() -> str:
    """PC ブラウザ用デバイスのトークンを返す（「ブラウザで開く」ボタン専用）。"""
    return _config.get("devices", {}).get("browser-local", {}).get("token", "")

def _find_device_by_token(token: str) -> tuple[str, dict] | None:
    """承認済み端末からトークンが一致するものを探す。(device_id, device情報) または None。"""
    # compare_digest は ASCII 以外の文字列を渡すと TypeError になる（Basic認証の
    # パスワード部などに何でも入れられる）。正規のトークンは必ず ASCII なので、
    # それ以外は照合せずに「誤トークン」として扱う。
    if not token or not token.isascii():
        return None
    for did, d in _config.get("devices", {}).items():
        if d.get("status") == "approved" and d.get("token") and secrets.compare_digest(token, d["token"]):
            return did, d
    return None

# ─── リクエスト本文の読み込み（上限付き） ────────────────────────────────────────
# request.json() は本文を上限なしで全部メモリに溜める（chunked 送信なら Content-Length
# の確認もすり抜ける）。認証前に届く本文はこれで上限付きで読む。
_MAX_JSON_BODY = 16 * 1024   # 端末登録の本文は 200 バイト程度。十分な余裕を見た上限

async def _read_json_object(request: Request, limit: int = _MAX_JSON_BODY) -> dict:
    """本文を最大 limit バイトまで読み、JSON オブジェクトとして返す。
    上限超えは 413、JSON でない・オブジェクトでない本文は 400。"""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, "Request body too large")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(413, "Request body too large")
    try:
        body = json.loads(buf)
    except Exception:   # 不正な JSON・深すぎる入れ子（RecursionError）など
        raise HTTPException(400, "Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    return body

# ─── ブルートフォース対策（IPごとに誤トークン回数を数えて一時ブロック） ──────────────
_AUTH_FAIL_LIMIT    = 10   # この期間内にこの回数誤ったらブロック
_AUTH_FAIL_WINDOW   = 300  # 失敗カウントの期間（秒）
_AUTH_BLOCK_SECONDS = 600  # ブロック時間（秒）

_auth_failures: dict[str, list[float]] = {}  # ip -> 失敗時刻のリスト（メモリのみ・再起動でリセット）
_auth_blocked:  dict[str, float]       = {}  # ip -> ブロック解除時刻 (time.time())
_auth_lock = threading.Lock()

def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"

def _is_blocked(ip: str) -> int:
    """ブロック中なら残り秒数（切り上げ・最低1）を返す。ブロックされていなければ0。"""
    with _auth_lock:
        until = _auth_blocked.get(ip, 0.0)
        if until <= time.time():
            _auth_blocked.pop(ip, None)
            return 0
        return int(until - time.time()) + 1

def _record_auth_failure(ip: str) -> None:
    """誤トークン/不正リクエストを記録し、規定回数を超えたら一定時間ブロックする。"""
    now = time.time()
    with _auth_lock:
        fails = [t for t in _auth_failures.get(ip, []) if now - t < _AUTH_FAIL_WINDOW]
        fails.append(now)
        if len(fails) >= _AUTH_FAIL_LIMIT:
            _auth_blocked[ip] = now + _AUTH_BLOCK_SECONDS
            _auth_failures.pop(ip, None)
            _log_queue.put(
                f"[認証] {ip} を{_AUTH_BLOCK_SECONDS // 60}分間ブロックしました"
                f"（{_AUTH_FAIL_WINDOW // 60}分以内に認証失敗{_AUTH_FAIL_LIMIT}回）"
            )
        else:
            _auth_failures[ip] = fails

def _clear_auth_failures(ip: str) -> None:
    """正規トークンでの認証成功時に呼ぶ。誤カウントとブロックを両方解除する。"""
    with _auth_lock:
        _auth_failures.pop(ip, None)
        _auth_blocked.pop(ip, None)

def _check_auth(request: Request) -> str:
    """全API共通の認証。承認済み端末のトークンのいずれかと一致すればOK。
      トークンの受け取り方:
        1. Authorization ヘッダ（アプリ=Bearer / ブラウザ=Basic）
        2. クエリ ?token=...（GUIの「ブラウザで開く」起動用。初回アクセスでCookie化）
        3. Cookie ms_token（一度トークン付きで開いた後の <img> 等）
      ブルートフォース対策: 正しいトークンは常に通す（再ペアリング直後の正規端末を
      ブロックで巻き込まない）。誤トークンが規定回数を超えたIPは一時ブロックする
      （未提示=未ログインの通常アクセスは失敗カウントしない）。
    """
    ip = _client_ip(request)
    supplied = (
        _extract_token(request.headers.get("authorization"))
        or request.query_params.get("token", "")
        or request.cookies.get("ms_token", "")
    )
    found = _find_device_by_token(supplied) if supplied else None
    if found:
        _clear_auth_failures(ip)
        # 戻り値は認証に使われた端末の名前（接続ログに「誰が」を出すため）。
        # 使わない呼び出し側は今までどおり受け取って捨ててよい。
        return str(found[1].get("name", ""))

    blocked_for = _is_blocked(ip)
    if blocked_for:
        raise HTTPException(
            status_code=429, detail="Too many failed attempts",
            headers={"Retry-After": str(blocked_for)},
        )
    if supplied:
        _record_auth_failure(ip)
    raise HTTPException(
        status_code=401, detail="Unauthorized",
        headers={"WWW-Authenticate": "Basic"},
    )

@api.get("/")
def root(request: Request, _: str = Depends(_check_auth)):
    _html = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MangaServer</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#1e1e2e;color:#cdd6f4;font-family:'Yu Gothic UI',sans-serif}
header{background:#181825;padding:10px 14px;display:flex;align-items:center;gap:10px;position:sticky;top:0;z-index:10;box-shadow:0 2px 8px #00000055;flex-wrap:wrap}
#logo{font-size:1.1em;color:#89b4fa;cursor:pointer;font-weight:bold;white-space:nowrap}
#logo:hover{color:#cba6f7}
#bread{font-size:12px;color:#a6adc8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0}
#bread button{background:#313244;border:none;color:#89b4fa;padding:2px 8px;border-radius:4px;cursor:pointer;font-size:12px;margin:0 2px}
#bread button:hover{background:#45475a}
#bread span.cur{color:#cdd6f4}
#search{width:200px;background:#313244;border:none;color:#cdd6f4;padding:6px 12px;border-radius:6px;font-size:13px;outline:none}
#search::placeholder{color:#585b70}
#cnt{color:#a6adc8;font-size:12px;white-space:nowrap}
#histbtn{background:#313244;border:none;color:#cba6f7;padding:6px 10px;border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap}
#histbtn:hover{background:#45475a}
#shelf{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:10px;padding:12px;align-items:start}
.fc{background:#181825;border-radius:10px;padding:8px;cursor:pointer;transition:transform .15s,box-shadow .15s}
.fc:hover{transform:scale(1.04);box-shadow:0 4px 16px #00000077}
.pv{display:grid;grid-template-columns:1fr 1fr;gap:2px;border-radius:6px;overflow:hidden;aspect-ratio:4/3;background:#313244}
.pv img{width:100%;height:100%;object-fit:cover;display:block}
.pv.c1{grid-template-columns:1fr}
.fn{font-size:12px;margin-top:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fct{font-size:10px;color:#585b70;margin-top:2px}
.bc{background:#181825;border-radius:8px;overflow:hidden;transition:transform .15s;cursor:pointer;position:relative}
.bc:hover{transform:scale(1.05)}
.cv{width:100%;aspect-ratio:5/7;object-fit:cover;display:block;background:#313244}
.tt{padding:4px 6px;font-size:10px;color:#a6adc8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hdel{position:absolute;top:3px;right:3px;width:22px;height:22px;line-height:21px;text-align:center;background:#000a;color:#f38ba8;border-radius:50%;font-size:15px;font-weight:bold;z-index:3}
#msg{text-align:center;padding:60px;color:#585b70}
/* ── リーダー ── */
#reader{display:none;position:fixed;inset:0;background:#000;z-index:200;align-items:center;justify-content:center;overflow:hidden}
#rpa{overflow:hidden;width:100%;height:100%;position:relative}
#rpt{display:flex;width:300vw;height:100%;transform:translateX(-100vw);will-change:transform;touch-action:pan-y}
.rps{width:100vw;flex:0 0 100vw;display:flex;align-items:center;justify-content:center}
.rp{max-height:100vh;object-fit:contain;user-select:none}
.rp.single{max-width:100vw}
.rp.spread{max-width:50vw}
#rmag{display:none;position:absolute;border:2px solid #89b4fa;border-radius:8px;pointer-events:none;z-index:5;background-repeat:no-repeat;box-shadow:0 2px 14px #000a}
#rmag.pin{border-color:#f9e2af}
#rzl{position:absolute;left:0;top:0;width:30%;height:80%;cursor:pointer;z-index:1}
#rzc{position:absolute;left:30%;top:10%;width:40%;height:80%;cursor:default;z-index:1}
#rzr{position:absolute;right:0;top:0;width:30%;height:80%;cursor:pointer;z-index:1}
#rui-top{display:none;position:absolute;top:0;left:0;right:0;height:20%;background:linear-gradient(#000c,transparent);align-items:center;gap:8px;padding:12px 16px;z-index:2}
#rui-bot{display:none;position:absolute;bottom:0;left:0;right:0;background:linear-gradient(transparent,#000d);flex-direction:column;align-items:center;padding:6px 0 10px;gap:6px;z-index:2}
.rbtn{background:rgba(30,30,46,.9);border:1px solid #45475a;color:#cdd6f4;padding:5px 12px;border-radius:6px;cursor:pointer;font-size:12px;white-space:nowrap}
.rbtn:hover{background:rgba(255,255,255,.12)}
.rbtn.on{border-color:#89b4fa;color:#89b4fa}
#rtitle-d{flex:1;color:#cdd6f4;font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
#rpager-d{color:#a6adc8;font-size:12px;white-space:nowrap}
#rslider{flex:1;accent-color:#89b4fa;min-width:0}
/* フィルムストリップ */
#rfilm-wrap{width:100%;overflow-x:auto;scroll-behavior:smooth}
#rfilm-wrap::-webkit-scrollbar{height:4px}
#rfilm-wrap::-webkit-scrollbar-thumb{background:#45475a;border-radius:2px}
#rfilm{display:flex;gap:4px;padding:6px 14px;align-items:flex-end;min-height:222px}
.rft{flex:0 0 144px;cursor:pointer;border:2px solid transparent;border-radius:4px;overflow:hidden;background:#313244;transition:border-color .1s}
.rft img{width:144px;height:198px;object-fit:cover;display:block}
/* ペア内部はLTR固定。ストリップ外側のdir=rtl継承で左右が二重反転しないようにする
   （左右ページの並びはJS側のappend順でメイン表示に合わせている） */
.rft.pair{flex:0 0 216px;display:flex;gap:1px;direction:ltr}
.rft.pair img{width:107px;height:198px;object-fit:cover;display:block}
.rft.cur{border-color:#89b4fa}
.rft:hover{border-color:#585b70}
</style>
</head>
<body>
<header>
  <span id="logo" onclick="go('')">MangaServer</span>
  <span id="bread"></span>
  <button id="histbtn" onclick="showHistory()">📖 続き/履歴</button>
  <input id="search" type="text" placeholder="タイトル検索..." oninput="doSearch()">
  <span id="cnt"></span>
</header>
<div id="msg">読み込み中...<br><small id="dbg" style="color:#585b70;font-size:11px"></small></div>
<div id="shelf"></div>

<div id="reader">
  <div id="rpa">
    <div id="rpt">
      <div class="rps" id="rsp"><img class="rp" alt=""><img class="rp" alt=""></div>
      <div class="rps" id="rsc"><img class="rp" alt=""><img class="rp" alt=""></div>
      <div class="rps" id="rsn"><img class="rp" alt=""><img class="rp" alt=""></div>
    </div>
  </div>
  <div id="rmag"></div>
  <div id="rzl" onclick="rLeftClick()"></div>
  <div id="rzc" onclick="rToggleUI()"></div>
  <div id="rzr" onclick="rRightClick()"></div>
  <div id="rui-top">
    <button class="rbtn" onclick="rClose()">← 本棚</button>
    <span id="rtitle-d"></span>
    <button class="rbtn on" id="rbtn-dir" onclick="rToggleDir()">右綴じ</button>
    <button class="rbtn" id="rbtn-spr" onclick="rToggleSpread()">単ページ</button>
    <button class="rbtn" id="rbtn-mag" onclick="rCycleMagSize()" title="長押しで虫眼鏡。表示中に Space か右クリックで固定（もう一度 Space / クリックで解除）">🔍 小</button>
    <button class="rbtn" id="rbtn-fs" onclick="rToggleFS()">⛶ 全画面</button>
    <button class="rbtn" onclick="rHideUI()" style="margin-left:auto">✕</button>
  </div>
  <div id="rui-bot">
    <div id="rfilm-wrap"><div id="rfilm"></div></div>
    <div style="display:flex;align-items:center;gap:10px;width:96%;max-width:1200px">
      <input id="rslider" type="range" min="0" value="0"
             oninput="rSeekInput(this.value)" onchange="rSeekChange(this.value)">
      <span id="rpager-d"></span>
    </div>
    <div id="rvol-nav" style="display:none;gap:16px">
      <button class="rbtn" id="rbtn-pvol" onclick="rNavVol(-1)">◀ 前の巻</button>
      <button class="rbtn" id="rbtn-nvol" onclick="rNavVol(+1)">次の巻 ▶</button>
    </div>
  </div>
</div>
<script>
const dbg=s=>{document.getElementById('dbg').textContent=s;};
let allBooks=[], curPath='', searching=false;
let _folderBooks=[];  // 現在表示中フォルダの本リスト（巻ナビ用）
const x=s=>s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');

// パスへ遷移
async function go(path){
  if(!_skipPush) history.pushState({v:'f', path}, '');
  if(searching){document.getElementById('search').value='';searching=false;}
  curPath=path;
  document.getElementById('cnt').textContent='読み込み中...';
  updateBread(path);
  dbg('fetch開始...');
  try{
    const r=await fetch('/api/folders?path='+encodeURIComponent(path));
    dbg('HTTP '+r.status);
    if(!r.ok){
      document.getElementById('msg').textContent='APIエラー: HTTP '+r.status;
      return;
    }
    const d=await r.json();
    dbg('JSON受信 folders='+JSON.stringify(d.folders?.length));
    if(!Array.isArray(d.folders)){
      document.getElementById('msg').textContent='レスポンス異常: '+JSON.stringify(d).slice(0,200);
      return;
    }
    render(d.folders, d.books||[]);
  }catch(e){
    document.getElementById('msg').textContent='接続エラー: '+e;
    dbg('catch: '+e);
  }
}

function render(folders, books){
  document.getElementById('msg').style.display='none';
  const fc=folders.map(f=>{
    const cls='c'+Math.min(f.ids.length,4);
    const imgs=f.ids.slice(0,4).map(id=>`<img src="/api/books/${x(id)}/cover" loading="lazy">`).join('');
    return `<div class="fc" data-path="${x(f.path)}" onclick="go(this.dataset.path)">
      <div class="pv ${cls}">${imgs}</div>
      <div class="fn">${x(f.name)}</div>
      <div class="fct">${f.count} 冊</div></div>`;
  }).join('');
  const bc=books.map(b=>
    `<div class="bc" title="${x(b.title)}" data-id="${x(b.id)}" data-title="${x(b.title)}" onclick="rOpen(this.dataset.id,this.dataset.title)">
      <img class="cv" src="/api/books/${x(b.id)}/cover" loading="lazy">
      <div class="tt">${x(b.title)}</div></div>`
  ).join('');
  document.getElementById('shelf').innerHTML=fc+bc;
  _folderBooks=books;  // 同フォルダ内の本リストを巻ナビ用に保持
  document.getElementById('cnt').textContent=
    (folders.length?folders.length+' フォルダ':'')+(folders.length&&books.length?' / ':'')+
    (books.length?books.length+' 冊':'');
}

function updateBread(path){
  if(!path){document.getElementById('bread').innerHTML='';return;}
  const parts=path.split('/');
  let html='<button data-path="" onclick="go(this.dataset.path)">⌂ 本棚</button>';
  let acc='';
  parts.forEach((p,i)=>{
    acc=acc?acc+'/'+p:p;
    html+=' / '+(i<parts.length-1
      ?`<button data-path="${x(acc)}" onclick="go(this.dataset.path)">${x(p)}</button>`
      :`<span class="cur">${x(p)}</span>`);
  });
  document.getElementById('bread').innerHTML=html;
}

// 全タイトル検索
function doSearch(){
  const q=document.getElementById('search').value.trim().toLowerCase();
  if(!q){searching=false;go(curPath);return;}
  searching=true;
  document.getElementById('bread').innerHTML='<span style="color:#585b70">検索結果</span>';
  const hit=allBooks.filter(b=>b.title.toLowerCase().includes(q));
  document.getElementById('cnt').textContent=hit.length+' 冊';
  document.getElementById('msg').style.display='none';
  document.getElementById('shelf').innerHTML=hit.map(b=>
    `<div class="bc" title="${x(b.title)}">
      <img class="cv" src="/api/books/${x(b.id)}/cover" loading="lazy">
      <div class="tt">${x(b.title)}</div></div>`
  ).join('');
}

// ── 読書履歴（localStorage に各本の最後のページを保存） ──
const HKEY='ms_progress';
function loadHist(){ try{return JSON.parse(localStorage.getItem(HKEY)||'{}');}catch(e){return {};} }
function saveProg(){
  if(!rId||!rTotal) return;
  const h=loadHist();
  h[rId]={page:rPage, total:rTotal, title:rTitle, ts:Date.now()};
  try{localStorage.setItem(HKEY, JSON.stringify(h));}catch(e){}
}
function getProg(id){ return loadHist()[id]; }
function clearHistory(){
  if(confirm('読書履歴をすべて消去しますか？')){ localStorage.removeItem(HKEY); showHistory(); }
}
function delHist(id){           // 履歴の個別削除（カードの×から。rOpenとはstopPropagationで分離）
  const h=loadHist(); delete h[id];
  try{localStorage.setItem(HKEY, JSON.stringify(h));}catch(e){}
  showHistory();
}
function showHistory(){
  if(searching){document.getElementById('search').value='';searching=false;}
  if(rIsOpen) rCloseUI();
  const h=loadHist();
  const items=Object.entries(h).map(([id,v])=>({id,...v})).sort((a,b)=>(b.ts||0)-(a.ts||0));
  document.getElementById('bread').innerHTML=
    '<button data-path="" onclick="go(this.dataset.path)">⌂ 本棚</button> / <span class="cur">続き/履歴</span>'+
    (items.length?' <button onclick="clearHistory()" style="color:#f38ba8">消去</button>':'');
  document.getElementById('cnt').textContent=items.length+' 冊';
  document.getElementById('msg').style.display='none';
  if(!items.length){
    document.getElementById('shelf').innerHTML=
      '<div style="grid-column:1/-1;text-align:center;padding:60px;color:#585b70">まだ読書履歴がありません</div>';
    return;
  }
  document.getElementById('shelf').innerHTML=items.map(b=>{
    const pct=b.total?Math.round((b.page+1)/b.total*100):0;
    return `<div class="bc" title="${x(b.title)}" data-id="${x(b.id)}" data-title="${x(b.title)}" onclick="rOpen(this.dataset.id,this.dataset.title)">
      <div class="hdel" data-id="${x(b.id)}" onclick="event.stopPropagation();delHist(this.dataset.id)" title="履歴から削除">×</div>
      <img class="cv" src="/api/books/${x(b.id)}/cover" loading="lazy">
      <div class="tt">${x(b.title)}</div>
      <div class="tt" style="color:#89b4fa">${(b.page||0)+1}/${b.total||'?'}・${pct}%</div></div>`;
  }).join('');
}

// ── リーダー ────────────────────────────────────────────
let rId='', rPage=0, rTotal=0, rTitle='';
let rRtl=true, rSpread=false, rUiOn=false, rIsOpen=false;
let _filmParity=0;  // フィルムストリップのペア区切りの偶奇（現在ページに追従）
let _skipPush=false; // popstate 経由のナビゲーション中は履歴を積まない
let rThumbTimer=null, rObs=null;
let rSiblings=[], rSiblingIdx=-1;  // 巻ナビ用: 同フォルダの本リストと現在位置

// ── スロット管理 ─────────────────────────────────────────
function rSetSlot(slotId,n){
  const slot=document.getElementById(slotId);
  const [ia,ib]=slot.querySelectorAll('img');
  if(n<0||n>=rTotal||!rId){
    ia.src='';ib.src='';ia.style.display='none';ib.style.display='';return;
  }
  ib.style.display='';
  ib.src='/api/books/'+rId+'/pages/'+n;
  if(rSpread&&n+1<rTotal){
    ia.style.display='';
    ia.src='/api/books/'+rId+'/pages/'+(n+1);
    ib.className='rp spread'; ia.className='rp spread';
    ib.style.order=rRtl?'2':'1'; ia.style.order=rRtl?'1':'2';
  } else {
    ia.src='';ia.style.display='none';
    ib.className='rp single'; ib.style.order='1';
  }
}
function rUpdateSlots(){
  // RTL: 次ページは左側から来るのでleftスロットに入れる
  // LTR: 次ページは右側から来るのでrightスロットに入れる
  rSetSlot('rsp', rRtl ? rPage+rStep() : rPage-rStep());
  rSetSlot('rsc', rPage);
  rSetSlot('rsn', rRtl ? rPage-rStep() : rPage+rStep());
}

// ── トラック操作 ──────────────────────────────────────────
function rPtSet(dx,animate){
  const t=document.getElementById('rpt');
  t.style.transition=animate?'transform 0.25s ease-out':'none';
  t.style.transform='translateX(calc(-100vw + '+dx+'px))';
}

async function rOpen(id,title){
  if(!_skipPush) history.pushState({v:'r', id, title}, '');
  rId=id; rPage=0; rTotal=0; rTitle=title;
  // 同フォルダ内での巻ナビ位置を確定
  const _si=_folderBooks.findIndex(b=>b.id===id);
  rSiblings=_si>=0?_folderBooks:[]; rSiblingIdx=_si;
  rUpdateVolNav();
  document.getElementById('rtitle-d').textContent=title;
  rIsOpen=true;
  document.getElementById('reader').style.display='flex';
  document.body.style.overflow='hidden';
  rPtSet(0,false);
  rHideUI();
  const info=await fetch('/api/books/'+id+'/info').then(r=>r.json());
  rTotal=info.count;
  document.getElementById('rslider').max=rTotal-1;
  rBuildFilm();
  // 保存された続きのページがあればそこから開く
  const pr=getProg(id);
  const start=(pr&&pr.page>0&&pr.page<rTotal)?pr.page:0;
  rLoad(start);
}

function rCloseUI(){
  // UIだけ閉じる（履歴操作なし）
  rIsOpen=false;
  if(rMagPinned) rMagUnpin(false);
  document.getElementById('reader').style.display='none';
  document.body.style.overflow='';
  ['rsp','rsc','rsn'].forEach(id=>{
    document.getElementById(id).querySelectorAll('img').forEach(i=>{i.src='';});
  });
  rPtSet(0,false);
  rHideUI();
}
function rClose(){
  // ボタン・Esc からの明示的な閉じる → 履歴を戻す
  history.back();
}

function rStep(){ return rSpread?2:1; }

// 巻ナビ: dir=-1で前の巻, +1で次の巻
function rNavVol(dir){
  const idx=rSiblingIdx+dir;
  if(idx<0||idx>=rSiblings.length) return;
  rOpen(rSiblings[idx].id, rSiblings[idx].title);
}
function rUpdateVolNav(){
  const hasPrev=rSiblingIdx>0;
  const hasNext=rSiblingIdx>=0&&rSiblingIdx<rSiblings.length-1;
  const wrap=document.getElementById('rvol-nav');
  const pbtn=document.getElementById('rbtn-pvol');
  const nbtn=document.getElementById('rbtn-nvol');
  wrap.style.display=(hasPrev||hasNext)?'flex':'none';
  // 右綴じ時は下部ナビの左右を反転（左=次の巻 / 右=前の巻）
  wrap.style.flexDirection=rRtl?'row-reverse':'row';
  // 右綴じ: 次の巻=左向き / 前の巻=右向き
  pbtn.textContent=rRtl?'前の巻 ▶':'◀ 前の巻';
  nbtn.textContent=rRtl?'◀ 次の巻':'次の巻 ▶';
  pbtn.style.visibility=hasPrev?'visible':'hidden';
  nbtn.style.visibility=hasNext?'visible':'hidden';
}

function rLoad(n){
  if(rTotal===0) return;
  // 先頭より前へ → 前の巻へ確認
  if(n<0){
    if(rSiblingIdx>0){
      const prev=rSiblings[rSiblingIdx-1];
      if(confirm('「'+prev.title+'」へ移動しますか？')) rOpen(prev.id,prev.title);
    }
    return;
  }
  // 末尾より後へ → 次の巻へ確認
  if(n>=rTotal){
    if(rSiblingIdx>=0 && rSiblingIdx<rSiblings.length-1){
      const next=rSiblings[rSiblingIdx+1];
      if(confirm('「'+next.title+'」へ移動しますか？')) rOpen(next.id,next.title);
    }
    return;
  }
  n=Math.max(0,Math.min(n,rTotal-1));
  if(rMagPinned) rMagUnpin(false);                  // 拡大像が前のページのまま残らないように
  rPage=n;
  rUpdateSlots();
  // 見開きで現在ページの偶奇が変わったら、フィルムのペア区切りを組み直して一致させる
  // （スライダー等で逆偶奇のページへ飛んだ時だけ。通常の±2送りでは発生しない）
  if(rSpread && (rPage%2)!==_filmParity) rBuildFilm();
  const label=(n+1)+(rSpread&&n+1<rTotal?'-'+(n+2):'')+' / '+rTotal;
  document.getElementById('rslider').value=n;
  document.getElementById('rpager-d').textContent=label;
  rFilmHL(n);
  saveProg();
}

// 読む方向に応じたクリック
function rLeftClick(){  rLoad(rPage+(rRtl?+rStep():-rStep())); }
function rRightClick(){ rLoad(rPage+(rRtl?-rStep():+rStep())); }

// 切り替え
function rToggleDir(){
  rRtl=!rRtl;
  const b=document.getElementById('rbtn-dir');
  b.textContent=rRtl?'右綴じ':'左綴じ';
  b.classList.toggle('on',rRtl);
  rUpdateSlots();
  rApplyRtlLayout();
  rUpdateVolNav();
  rBuildFilm();
  rFilmHL(rPage);
}

function rToggleSpread(){
  rSpread=!rSpread;
  const b=document.getElementById('rbtn-spr');
  b.textContent=rSpread?'見開き':'単ページ';
  b.classList.toggle('on',rSpread);
  rBuildFilm();
  rLoad(rPage);
}

function rApplyMode(){ rUpdateSlots(); }

// フィルム・スライダーの向き適用
function rApplyRtlLayout(){
  // dir="rtl" だけで flex items が右始まりになる。row-reverse と併用すると打ち消し合うので使わない
  const wrap=document.getElementById('rfilm-wrap');
  const slider=document.getElementById('rslider');
  wrap.dir   = rRtl ? 'rtl' : 'ltr';
  slider.dir = rRtl ? 'rtl' : 'ltr';
}

// フィルムストリップ（見開き中はメイン表示と同じペアで区切る）
function rBuildFilm(){
  if(rObs){rObs.disconnect();rObs=null;}
  const film=document.getElementById('rfilm');
  film.innerHTML='';
  const wrap=document.getElementById('rfilm-wrap');
  const step=rStep();
  const mkImg=n=>{
    const img=document.createElement('img');
    img.alt=''; img.dataset.src='/api/books/'+rId+'/pages/'+n;
    return img;
  };
  const mkTile=(a,b)=>{   // a=主ページ, b=ペア相手(なければnull)
    const hasPair=b!==null;
    const d=document.createElement('div');
    d.className='rft'+(hasPair?' pair':'');
    d.dataset.page=a;
    if(hasPair) d.dataset.page2=b;
    d.onclick=()=>rLoad(a);
    if(hasPair){
      // 右綴じ: ページ番号が大きい方(後のページ)を左に置く（メイン表示の並びに合わせる）
      const imgA=mkImg(a), imgB=mkImg(b);
      if(rRtl){ d.appendChild(imgB); d.appendChild(imgA); }
      else    { d.appendChild(imgA); d.appendChild(imgB); }
    } else {
      d.appendChild(mkImg(a));
    }
    film.appendChild(d);
  };
  // メイン表示は常に (rPage, rPage+1) をペアにするので、フィルムも「現在ページと
  // 同じ偶奇」でペアを区切る。偶奇が奇数側なら先頭1枚を単独表示して帳尻を合わせる。
  _filmParity = step===2 ? (rPage%2) : 0;
  let i=0;
  if(_filmParity===1 && rTotal>0){ mkTile(0,null); i=1; }
  for(; i<rTotal; i+=step){
    const hasPair=step===2&&i+1<rTotal;
    mkTile(i, hasPair?i+1:null);
  }
  rApplyRtlLayout();
  rObs=new IntersectionObserver(entries=>{
    entries.forEach(e=>{
      if(e.isIntersecting){
        e.target.querySelectorAll('img').forEach(img=>{
          if(img.dataset.src){img.src=img.dataset.src;delete img.dataset.src;}
        });
      }
    });
  },{root:wrap,rootMargin:'0px 400px'});
  film.querySelectorAll('.rft').forEach(d=>rObs.observe(d));
}

function rFilmHL(n,behavior){
  const film=document.getElementById('rfilm');
  film.querySelectorAll('.rft.cur').forEach(d=>d.classList.remove('cur'));
  let cur=film.querySelector('[data-page="'+n+'"]');
  if(!cur) cur=film.querySelector('[data-page2="'+n+'"]');
  if(cur){cur.classList.add('cur');cur.scrollIntoView({inline:'center',block:'nearest',behavior:behavior||'smooth'});}
}

// UI 表示/非表示（中央クリックのみ、自動消去なし）
function rShowUI(){
  rUiOn=true;
  document.getElementById('rui-top').style.display='flex';
  document.getElementById('rui-bot').style.display='flex';
  // フィルムは非表示中(display:none)だとscrollIntoViewが効かず先頭のまま残るため、
  // 表示にした直後に現在ページへ即スクロールしてメインと位置を合わせる。
  requestAnimationFrame(()=>rFilmHL(rPage,'auto'));
}
function rHideUI(){
  rUiOn=false;
  document.getElementById('rui-top').style.display='none';
  document.getElementById('rui-bot').style.display='none';
}
function rToggleUI(){ rUiOn?rHideUI():rShowUI(); }

// スライダー（ドラッグ中はページ番号更新、離したらジャンプ）
function rSeekInput(v){
  const n=parseInt(v);
  document.getElementById('rpager-d').textContent=(n+1)+' / '+rTotal;
  rFilmHL(n);
}
function rSeekChange(v){ rLoad(parseInt(v)); }

// マウスホイール（リーダー表示中のみ）
document.addEventListener('wheel',e=>{
  if(!rIsOpen) return;
  e.preventDefault();
  rLoad(rPage+(e.deltaY>0?+rStep():-rStep()));
},{passive:false});

// ミドルクリック → 見開き切り替え
document.addEventListener('mousedown',e=>{
  if(!rIsOpen) return;
  if(e.button===1){e.preventDefault();rToggleSpread();}
});

// ── 虫眼鏡（長押しで拡大レンズ・指/カーソル追従・離すと消える） ──
let rMagOn=false, rMagTimer=null, rMagJustEnded=false;
// 固定: 虫眼鏡を出したまま Space か右クリックすると、ボタンを離しても表示が残る
// （Googleレンズ等に拡大像を読ませる用）。解除は クリック / Space / Esc / ページ送り。
let rMagPinned=false;
// レンズの幅/高さ(px)。本に合わせ横長。サイズはボタンで小/中/大を切替（localStorageに保持）。
// 拡大率は一律 RMAG_SCALE（窓の大きさだけ変え、拡大倍率は小と同じにする）。
// 画面より大きいサイズを選んでも、rMagAt内で縦横比を保ち画面に収まる最大へ自動縮小する。
const RMAG_SCALE=2;
const RMAG_PRESETS=[
  {w:640,  h:480 },    // 小（従来サイズ）
  {w:880,  h:660 },    // 中（窓だけ拡大）
  {w:1120, h:840 },    // 大
  {w:2400, h:1800},    // 特大（大型モニタ向け。画面に収まらなければ自動縮小）
];
const RMAG_LABELS=['🔍 小','🔍 中','🔍 大','🔍 特大'];
let rMagSizeIdx=parseInt(localStorage.getItem('ms_magsize')||'0',10);
if(isNaN(rMagSizeIdx)||rMagSizeIdx<0||rMagSizeIdx>=RMAG_PRESETS.length) rMagSizeIdx=0;
document.getElementById('rbtn-mag').textContent=RMAG_LABELS[rMagSizeIdx];   // 保存済みサイズをボタンに反映
function rCycleMagSize(){
  rMagSizeIdx=(rMagSizeIdx+1)%RMAG_PRESETS.length;
  try{localStorage.setItem('ms_magsize',rMagSizeIdx);}catch(e){}
  document.getElementById('rbtn-mag').textContent=RMAG_LABELS[rMagSizeIdx];
}
function rMagAt(cx,cy){
  const mag=document.getElementById('rmag');
  mag.style.display='none';                         // 自分を除外して直下の画像を取得
  // クリックゾーン(#rzl/#rzc/#rzr, z-index:1)が画像の上に重なるため、最前面しか返さない
  // elementFromPoint ではゾーンdivが返り画像が取れない。全要素から .rp 画像を探す。
  const el=document.elementsFromPoint(cx,cy).find(
    n=>n.tagName==='IMG'&&n.classList.contains('rp')&&n.src);
  if(!el) return;  // 画像外なら出さない
  // 選択サイズ。枠線(2px)も含め画面内に収める。大きすぎる場合は縦横比を保って収まる最大へ縮小（縮小のみ）。
  const preset=RMAG_PRESETS[rMagSizeIdx];
  const BORDER=2;                                   // #rmag の枠線。左右/上下とも枠ごとはみ出さないよう差し引く
  const maxW=window.innerWidth -BORDER*2, maxH=window.innerHeight-BORDER*2;
  const fit=Math.min(1, maxW/preset.w, maxH/preset.h);
  const RMAG_W=Math.round(preset.w*fit), RMAG_H=Math.round(preset.h*fit);
  const rect=el.getBoundingClientRect();
  const ix=cx-rect.left, iy=cy-rect.top;            // 画像内のポインタ座標
  // レンズ枠はカーソル中心が基準だが、画面(ビューポート)からはみ出さないようクランプ。
  // 枠が端で止まっても、枠内のカーソル位置(curX,curY)に合わせて拡大像をずらすので
  // 「枠は画面内に留まり、カーソル位置で見える部分が変わる」挙動になる。
  let lx=cx-RMAG_W/2, ly=cy-RMAG_H/2;
  lx=Math.max(0, Math.min(lx, maxW-RMAG_W));
  ly=Math.max(0, Math.min(ly, maxH-RMAG_H));
  const curX=cx-lx, curY=cy-ly;                     // レンズ枠内でのカーソル位置
  mag.style.backgroundImage='url("'+el.src+'")';
  mag.style.backgroundSize=(rect.width*RMAG_SCALE)+'px '+(rect.height*RMAG_SCALE)+'px';
  mag.style.backgroundPosition=(curX-ix*RMAG_SCALE)+'px '+(curY-iy*RMAG_SCALE)+'px';
  mag.style.width=RMAG_W+'px'; mag.style.height=RMAG_H+'px';
  mag.style.left=lx+'px'; mag.style.top=ly+'px';
  mag.style.display='block';
}
function rMagStart(cx,cy){ rMagOn=true; rMagAt(cx,cy); }
function rMagPin(){
  rMagPinned=true; rMagJustEnded=true;              // ボタンを離した時の click（ページ送り）を握りつぶす
  document.getElementById('rmag').classList.add('pin');
}
function rMagUnpin(swallowClick){
  rMagStop();
  if(!swallowClick) rMagJustEnded=false;            // キー/ページ送りでの解除は後続の click が無い
}
function rMagStop(){
  if(rMagOn) rMagJustEnded=true;                    // 直後の click（ページ送り/UI）を1回握りつぶす
  rMagOn=false; rMagPinned=false;
  if(rMagTimer){clearTimeout(rMagTimer); rMagTimer=null;}
  document.getElementById('rmag').style.display='none';
  document.getElementById('rmag').classList.remove('pin');
}

// ── スムーズスワイプ（カルーセル）＋ 長押し虫眼鏡 ───────────────
let rDragX=null, rDragY=null, rDragging=false;
const rdr=document.getElementById('reader');
// 虫眼鏡終了直後のクリックを無効化（capture で先取り）
rdr.addEventListener('click',e=>{
  if(rMagJustEnded){ e.stopPropagation(); e.preventDefault(); rMagJustEnded=false; }
}, true);
// マウス長押し
rdr.addEventListener('mousedown',e=>{
  if(e.target.closest('#rui-top,#rui-bot')) return;
  // 虫眼鏡を出したまま右クリック → 固定（そのままブラウザの右クリックメニューが出る）
  if(e.button===2&&rMagOn&&!rMagPinned){ rMagPin(); return; }
  if(e.button!==0) return;
  if(rMagPinned){ rMagUnpin(true); return; }        // 固定中のクリックは解除だけ（ページ送りしない）
  const cx=e.clientX, cy=e.clientY;
  rMagTimer=setTimeout(()=>rMagStart(cx,cy), 320);
});
rdr.addEventListener('mousemove',e=>{
  if(rMagPinned) return;                            // 固定中はカーソルに追従させない
  if(rMagOn){ e.preventDefault(); rMagAt(e.clientX,e.clientY); }
  else if(rMagTimer){ clearTimeout(rMagTimer); rMagTimer=null; }
});
window.addEventListener('mouseup',()=>{ if(!rMagPinned&&(rMagOn||rMagTimer)) rMagStop(); });
// タッチ
rdr.addEventListener('touchstart',e=>{
  if(e.target.closest('#rui-top,#rui-bot')) return;
  rDragX=e.touches[0].clientX;
  rDragY=e.touches[0].clientY;
  rDragging=false;
  rPtSet(0,false);
  const cx=rDragX, cy=rDragY;
  rMagTimer=setTimeout(()=>{ if(!rDragging) rMagStart(cx,cy); }, 380);  // 動かさず長押し
},{passive:true});
rdr.addEventListener('touchmove',e=>{
  if(rMagOn){ e.preventDefault(); rMagAt(e.touches[0].clientX,e.touches[0].clientY); return; }
  if(rDragX===null) return;
  const dx=e.touches[0].clientX-rDragX;
  const dy=e.touches[0].clientY-rDragY;
  if(!rDragging){
    if(Math.abs(dx)<8&&Math.abs(dy)<8) return;
    if(rMagTimer){clearTimeout(rMagTimer); rMagTimer=null;}   // 動いた→長押しをキャンセル
    if(Math.abs(dy)>=Math.abs(dx)){rDragX=null;return;}
    rDragging=true;
  }
  e.preventDefault();
  rPtSet(dx,false);
},{passive:false});
rdr.addEventListener('touchend',e=>{
  if(rMagTimer){clearTimeout(rMagTimer); rMagTimer=null;}
  if(rMagOn){ rMagStop(); rDragX=null; rDragging=false; return; }
  if(rDragX===null) return;
  const dx=e.changedTouches[0].clientX-rDragX;
  const wasDrag=rDragging;
  rDragX=null; rDragging=false;
  if(!wasDrag) return;
  const W=window.innerWidth;
  // RTL: 右スワイプ(dx>0)=次ページ  LTR: 左スワイプ(dx<0)=次ページ
  const advance = rRtl ? (dx>0) : (dx<0);
  const target  = rPage + (advance ? rStep() : -rStep());
  if(Math.abs(dx)>W*0.4&&target>=0&&target<rTotal){
    // advance===rRtl のとき +W(右へスライド=左スロット表示)、それ以外は -W
    rPtSet((advance===rRtl)?W:-W, true);
    document.getElementById('rpt').addEventListener('transitionend',()=>{
      rLoad(target);
      rPtSet(0,false);
    },{once:true});
  } else {
    rPtSet(0,true);
  }
},{passive:true});

// 全画面
function rToggleFS(){
  const el=document.documentElement;
  const isFs=document.fullscreenElement||document.webkitFullscreenElement;
  if(!isFs){
    const fn=el.requestFullscreen||el.webkitRequestFullscreen;
    if(fn) fn.call(el);
  } else {
    const fn=document.exitFullscreen||document.webkitExitFullscreen;
    if(fn) fn.call(document);
  }
}
document.addEventListener('fullscreenchange',()=>{
  const b=document.getElementById('rbtn-fs');
  if(b) b.textContent=document.fullscreenElement?'⛶ 縮小':'⛶ 全画面';
});
document.addEventListener('webkitfullscreenchange',()=>{
  const b=document.getElementById('rbtn-fs');
  if(b) b.textContent=document.webkitFullscreenElement?'⛶ 縮小':'⛶ 全画面';
});

// キーボード
document.addEventListener('keydown',e=>{
  if(!rIsOpen) return;
  // 虫眼鏡の固定/解除（Space）。固定中の Esc は本を閉じずに解除だけ行う。
  if(e.key===' '&&rMagOn){
    e.preventDefault();
    if(!e.repeat){ if(rMagPinned) rMagUnpin(false); else rMagPin(); }
    return;
  }
  if(e.key==='Escape'&&rMagPinned){ rMagUnpin(false); return; }
  if(e.key==='ArrowRight') rLoad(rPage+(rRtl?-rStep():+rStep()));
  else if(e.key==='ArrowLeft')  rLoad(rPage+(rRtl?+rStep():-rStep()));
  else if(e.key==='ArrowDown')  rLoad(rPage+rStep());
  else if(e.key==='ArrowUp')    rLoad(rPage-rStep());
  else if(e.key==='Escape') rClose();
});

// 戻るボタン対応
window.addEventListener('popstate', e=>{
  const st=e.state;
  _skipPush=true;
  if(rIsOpen) rCloseUI();
  if(!st||st.v==='f') go(st?.path??'');
  else if(st.v==='r') rOpen(st.id, st.title, st.rel||'');
  setTimeout(()=>{_skipPush=false;},0);
});

async function init(){
  dbg('JS起動');
  try{
    // 初回は replaceState（初期状態として記録。pushState しない）
    history.replaceState({v:'f', path:''}, '');
    _skipPush=true;
    await go('');
    _skipPush=false;
    fetch('/api/books').then(r=>r.json()).then(d=>{allBooks=d;});
  }catch(e){document.getElementById('msg').textContent='初期化エラー: '+e;}
}
init();
</script>
</body>
</html>"""
    resp = HTMLResponse(_html, headers={"Cache-Control": "no-store"})
    # 「ブラウザで開く」など ?token= 付きで開かれたら、トークンをCookieに保存する。
    # <img src="/api/..."> はリクエストヘッダを付けられないので、Cookieで認証を通す。
    qtoken = request.query_params.get("token")
    if qtoken:
        resp.set_cookie("ms_token", qtoken, httponly=True, samesite="lax",
                        max_age=60 * 60 * 24 * 365)
    return resp

@api.post("/api/devices/register")
async def register_device(request: Request):
    """端末登録（認証不要）。LANペアリング時に発行したノンスで正当性を確認する。"""
    body = await _read_json_object(request)
    reg_nonce   = str(body.get("reg_nonce",   ""))
    device_id   = str(body.get("device_id",   ""))[:64]
    device_name = str(body.get("device_name", "Android"))[:50]
    if not device_id:
        raise HTTPException(400, "device_id required")
    # ノンス検証（メモリ内・使い捨て）
    if reg_nonce not in _reg_nonces or time.time() > _reg_nonces[reg_nonce]:
        _reg_nonces.pop(reg_nonce, None)
        raise HTTPException(403, "Invalid or expired registration nonce")
    del _reg_nonces[reg_nonce]
    devices = _config.setdefault("devices", {})
    # 既承認端末の再ペアリング（トークンは変えない）
    if device_id in devices and devices[device_id].get("status") == "approved":
        _log_queue.put(f"[認証] 既承認端末が再ペアリング: {device_name}")
        return {"status": "already_approved", "token": devices[device_id].get("token", "")}
    reg_token = secrets.token_urlsafe(32)
    devices[device_id] = {
        "name":         device_name,
        "status":       "pending",
        "reg_token":    reg_token,
        "requested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    save_config(_config)
    _log_queue.put(
        f"[認証] 新端末が接続要求中: {device_name} ({device_id[:8]}) "
        f"— GUIの「端末」欄で承認してください"
    )
    return {"status": "pending", "reg_token": reg_token}


@api.get("/api/devices/status")
async def device_status(request: Request):
    """端末承認状態をポーリング。承認済みになったらトークンを返す。
    ブルートフォース対策: reg_token不一致(404)が続いたIPは一時ブロックする
    （正規端末は自分のreg_tokenが常に一致するため、ブロック中でも404にはならず通る）。
    """
    ip = _client_ip(request)
    reg_token = request.query_params.get("reg_token", "")
    if not reg_token:
        raise HTTPException(400, "reg_token required")
    for device_id, device in _config.get("devices", {}).items():
        rt = device.get("reg_token", "")
        if not rt:
            continue
        try:
            match = secrets.compare_digest(reg_token, rt)
        except Exception:
            continue
        if not match:
            continue
        _clear_auth_failures(ip)
        status = device.get("status", "pending")
        if status == "pending":
            return {"status": "pending"}
        if status == "approved":
            return {"status": "approved", "token": device.get("token", "")}
        raise HTTPException(403, "Device revoked")

    blocked_for = _is_blocked(ip)
    if blocked_for:
        raise HTTPException(status_code=429, detail="Too many failed attempts",
                             headers={"Retry-After": str(blocked_for)})
    _record_auth_failure(ip)
    raise HTTPException(404, "Not found")


def _conn_type(ip: str) -> str:
    """クライアントIPから接続経路を判定する。
    デュアルスタックソケットはIPv4接続を ::ffff:x.x.x.x 形式で渡すので正規化する。
    IPv6はNATが無いため、同じWi-Fi LAN上の端末でもグローバルに見えるアドレスを
    SLAACで持つ。サーバー自身のIPv6（get_global_ipv6）と同じ/64プレフィックスなら
    「外部直結」ではなく同一LANとして判定する（誤って毎回再接続トリガーが走る
    ことはないが、ログの接続種別表示が実態と合っていなかったため修正）。"""
    if ip in ("127.0.0.1", "::1", "unknown"):
        return "ローカル"
    try:
        addr = ipaddress.ip_address(ip)
        if addr.ipv4_mapped:          # ::ffff:x.x.x.x → IPv4として扱う
            ip = str(addr.ipv4_mapped)
    except Exception:
        pass
    if ":" in ip:
        own_v6 = _detect_global_ipv6()  # LAN判定は広告OFFトグルの影響を受けない
        if own_v6 and ip.split(":")[:4] == own_v6.split(":")[:4]:
            return "LAN(IPv6)"
        return "IPv6直結"
    if _is_global_ipv4(ip):
        return "IPv4外部"
    return "LAN"

@api.get("/api/status")
def status(request: Request, who: str = Depends(_check_auth)):
    ip  = _client_ip(request)
    conn_type = _conn_type(ip)
    # Firebaseとは無関係なローカルログ（接続種別が変わった時だけ記録。スパム防止）。
    # 「誰が繋いだのか」が分かるように端末名も出す。IPだけでは分からない
    # （携帯回線のIPv4は繋ぎ直すたびに変わるし、家の外からは1つのIPに何台も相乗りする）。
    # 控えの鍵を (IP, 端末名) にしたので、同じIPから別の端末が来れば1行出る一方、
    # 同じ端末が毎秒ポーリングしても増えない。
    if _http_conn_log.get((ip, who)) != conn_type:
        _http_conn_log[(ip, who)] = conn_type
        label = f"端末「{who}」 " if who else ""
        _log_queue.put(f"[HTTP] 接続: {label}{ip} ({conn_type})")
    # 外からの要求がここまで届いたことをログファイルにだけ残す。
    # 「外から繋がらない」時、原因は要求が届いたかどうかで分かれる。届いていれば
    # ルーターの転送は生きていて、アプリが待ち切れずに諦めた（resolveBaseUrl は
    # 4秒で打ち切る）。届いていなければ転送が効いていない（この機種は表に行を
    # 残したまま中で転送を止めることがある）。今までこの区別が付かなかった:
    # 成功した要求はアクセスログに残らず（200は出ない）、上の「接続:」は接続種別が
    # 変わった時だけなので、同じ端末では最初の1回しか出ない。
    if conn_type in ("IPv4外部", "IPv6直結"):
        _now = time.monotonic()
        if _now - _ext_hit_log.get(ip, 0.0) >= _EXT_HIT_LOG_INTERVAL:
            _ext_hit_log[ip] = _now
            _log_queue.put_file_only(f"[外部] 到達: {ip} ({conn_type})")
    return {
        "books": len(_books),
        "unrar": UNRAR_AVAILABLE,
        "version": "1.0",
        # 認証後だけ返す（認証前の応答には版を出さない＝目印削減の方針を維持）。
        "server_version": APP_VERSION,
        # サーバーがGitHubで見つけた新しい版（無ければ空）。アプリはこれを見て
        # 「PCに新しい版があります」を出す＝アプリ側の目安（minRecommendedServerVersion）を
        # 上げてアプリを出し直さなくても、端末が更新に気付ける。
        # 中身を入れるのは start_update_check と _on_update_checked（要求の度に読む）。
        "update_available": _update_latest,
    }

@api.get("/api/books")
def list_books(_: str = Depends(_check_auth)):
    """本棚一覧（相対パス付き）。Android の書棚画面・全文検索で使う。"""
    _note_user_activity()
    return [
        {"id": bid, "title": info["title"], "rel": info.get("rel", ".")}
        for bid, info in _books.items()
    ]

@api.get("/api/folders")
def list_folders(path: str = "", _: str = Depends(_check_auth)):
    """
    指定パス直下のサブフォルダ一覧と直置き本を返す。
    path="" → ルート, path="ジャンル1" → その直下
    """
    _note_user_activity()
    subfolders: dict[str, dict] = {}
    direct_books: list[dict]    = []

    for bid, info in _books.items():
        rel = info.get("rel", ".")

        if path == "":
            if rel == ".":
                direct_books.append({"id": bid, "title": info["title"]})
            else:
                top = rel.split("/")[0]
                if top not in subfolders:
                    subfolders[top] = {"name": top, "path": top, "count": 0, "ids": []}
                subfolders[top]["count"] += 1
                if len(subfolders[top]["ids"]) < 4:
                    subfolders[top]["ids"].append(bid)
        else:
            if rel == path:
                direct_books.append({"id": bid, "title": info["title"]})
            elif rel.startswith(path + "/"):
                rest = rel[len(path) + 1:]
                sub  = rest.split("/")[0]
                full = path + "/" + sub
                if sub not in subfolders:
                    subfolders[sub] = {"name": sub, "path": full, "count": 0, "ids": []}
                subfolders[sub]["count"] += 1
                if len(subfolders[sub]["ids"]) < 4:
                    subfolders[sub]["ids"].append(bid)

    return {
        "path":    path,
        "folders": sorted(subfolders.values(), key=lambda x: natural_key(x["name"])),
        "books":   sorted(direct_books,        key=lambda b: natural_key(b["title"])),
    }

@api.get("/api/books/{bid}/info")
def book_info(bid: str, _: str = Depends(_check_auth)):
    """ページ数など詳細情報。初回アクセス時にページ一覧をキャッシュする。"""
    _note_user_activity()   # 本を開いた直後の先頭ページ取得を、先読みより優先させる
    info = _books.get(bid)
    if not info:
        raise HTTPException(404, "Book not found")
    if "pages" not in info:
        info["pages"] = get_page_list(info["path"])
    start_warm(bid)   # 本を開いた合図 → 全ページをバックグラウンドで温め始める
    return {"id": bid, "title": info["title"], "count": len(info["pages"])}

@api.get("/api/connection-info")
def api_connection_info(_: str = Depends(_check_auth)):
    """外部接続用の接続情報（LAN内でアプリが受け取り保存する。Phase 2でroomId/トークンも追加予定）。"""
    return _connection_info()

@api.get("/api/books/{bid}/cover")
def book_cover(bid: str, request: Request, _: str = Depends(_check_auth)):
    """表紙サムネイル JPEG を返す。失敗時はグレー画像を返す（500は出さない）。"""
    _note_user_activity()   # 書棚の閲覧中も背景の表紙プリロードを止めて、表示中の表紙を優先する
    cached = _cover_get(bid)
    if cached:
        return _cover_response(cached, request)
    info = _books.get(bid)
    if not info:
        return Response(_placeholder_jpeg(), media_type="image/jpeg")
    try:
        if "pages" not in info:
            info["pages"] = get_page_list(info["path"])
        if not info["pages"]:
            return Response(_placeholder_jpeg(), media_type="image/jpeg")
        data = read_raw_image(info["path"], info["pages"][0])
        img  = Image.open(io.BytesIO(data)).convert("RGB")
        img.thumbnail((COVER_W, COVER_H), Image.LANCZOS)
        buf  = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        _cover_put(bid, buf.getvalue())
        return _cover_response(buf.getvalue(), request)
    except Exception as e:
        # 同じエラーは1回だけログに出す
        key = f"{type(e).__name__}:{str(e)[:80]}"
        if key not in _cover_errors:
            _cover_errors.add(key)
            _log_queue.put_file_only(
                f"[WARN] 表紙取得失敗 ({info.get('title','')[:30]}): {e}")
        return Response(_placeholder_jpeg(), media_type="image/jpeg")

@api.get("/api/books/{bid}/pages/{n}")
def get_page(bid: str, n: int, w: int = 0, _: str = Depends(_check_auth)):
    """n ページ目の画像 JPEG を返す（スマホ向けにリサイズ済み・ディスクキャッシュ付き）。

    `?w=` を付けるとその幅のサムネイルを返す（アプリのフィルムストリップ用）。
    付けない従来のリクエストは今まで通り通常サイズを返す。
    """
    _note_user_activity()   # 読書中はバックグラウンドのキャッシュ生成を止めて応答を優先する
    info = _books.get(bid)
    if not info:
        raise HTTPException(404, "Book not found")
    if "pages" not in info:
        info["pages"] = get_page_list(info["path"])
    if n < 0 or n >= len(info["pages"]):
        raise HTTPException(404, f"Page {n} out of range (0-{len(info['pages'])-1})")

    # ── サムネイル要求 ──
    if 0 < w <= THUMB_W_MAX:
        try:
            return Response(_page_thumb_bytes(bid, info, n, w), media_type="image/jpeg")
        except Exception as e:
            raise HTTPException(500, str(e))

    # ── キャッシュ命中: アーカイブを開かず・リサイズせずディスクから即返す ──
    cache_path = _page_cache_path(bid, n)
    if cache_path.exists():
        try:
            return Response(cache_path.read_bytes(), media_type="image/jpeg")
        except OSError:
            pass  # 壊れていれば下で作り直す

    # ── キャッシュ未命中: 生成 → 保存 → 配信 ──
    try:
        data = read_raw_image(info["path"], info["pages"][n])
        jpeg = resize_jpeg(data)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

    _page_cache_put(cache_path, jpeg)   # 保存失敗時も内部で握りつぶし、配信は成功させる
    return Response(jpeg, media_type="image/jpeg")

@api.post("/api/scan")
def api_scan(_: str = Depends(_check_auth)):
    """本棚を再スキャンする。"""
    n = scan_books(_config.get("scan_dirs", []))
    return {"books": n}

# ─── WebRTC P2P シグナリング ──────────────────────────────────────────────────
# Firebase Realtime DB + aiortc でP2P接続を確立し、データチャネルでAPIをトンネル化する。
# Firebase未設定 / aiortcが未インストールの場合は起動しない（LAN/VPN動作に影響なし）。
# 必要パッケージ: pip install aiortc
import struct
import urllib.request
import urllib.error
import urllib.parse

_signaling_running: bool = False        # シグナリングを動かすべきか（終了時/恒久的な設定不備でFalse）
_signaling_auth:    dict | None = None   # 終了時の presence 削除用
# ── 待受の見張り ──
# 待受が数日〜11日で黙って止まり（スレッドが死ぬ/どこかで固まる）、外出先のアプリが
# WebRTCに転落しても誰も応答しない状態が続いていた。ループは世代番号を持ち、見張りが
# 張り直すと古いループは自分が古いと気付いて抜ける（固まったままなら放置＝デーモン）。
_signaling_gen: int = 0
_signaling_thread: threading.Thread | None = None
_signaling_heartbeat: float = 0.0       # ループが回っている印（time.monotonic）
_signaling_stage: str = ""              # 今どこで待っているか（固まった時のログ用）
_signaling_watchdog_started: bool = False
SIGNALING_STALL_SECONDS = 300           # これだけ印が更新されなければ固まったとみなす
SIGNALING_BACKOFF_MIN = 60              # 張り直しの間隔（失敗が続くと倍々で最大まで延ばす）
SIGNALING_BACKOFF_MAX = 600
_active_peers:  dict     = {}   # session_id → RTCPeerConnection
_ipv6_monitor_running: bool = False


def _fb_cfg() -> dict | None:
    """有効なFirebase設定を返す。config.json側の値があれば優先、無ければ
    開発者既定(DEFAULT_FIREBASE)を使う。どちらも未設定なら None（=P2P無効）。"""
    user_fb = _config.get("firebase", {}) or {}
    api_key      = user_fb.get("api_key")      or DEFAULT_FIREBASE.get("api_key", "")
    database_url = user_fb.get("database_url") or DEFAULT_FIREBASE.get("database_url", "")
    if not api_key or not database_url:
        return None
    return {"api_key": api_key, "database_url": database_url}


class _FbAuthError(Exception):
    """Firebaseが401を返した（idTokenの期限切れ等）。呼び出し側で再認証する。"""
    pass


def _http_json(url: str, method: str = "GET",
               data: dict | None = None, token: str = "") -> dict | None:
    """Firebase REST API の同期呼び出し。urllib 標準ライブラリのみ使用。
    401（認証切れ）は _FbAuthError を送出し、呼び出し側で再認証＆リトライさせる。"""
    if token:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}auth={token}"
    req = urllib.request.Request(url, method=method)
    req.add_header("Content-Type", "application/json")
    body = json.dumps(data).encode("utf-8") if data is not None else None
    try:
        with urllib.request.urlopen(req, data=body, timeout=10) as r:
            text = r.read().decode("utf-8")
            return json.loads(text) if text.strip() not in ("", "null") else None
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise _FbAuthError(url)
        _log_queue.put(f"[WebRTC] Firebase HTTP {e.code}: {url}")
    except Exception as e:
        _log_queue.put(f"[WebRTC] 通信エラー: {e}")
    return None


def _fb_get(db_url: str, path: str, token: str) -> dict | None:
    return _http_json(f"{db_url}/{path}.json", token=token)


def _fb_put(db_url: str, path: str, data, token: str) -> None:
    _http_json(f"{db_url}/{path}.json", method="PUT", data=data, token=token)


def _firebase_anon_signin(api_key: str) -> str | None:
    """Firebase匿名認証でidTokenを取得する。"""
    try:
        result = _http_json(
            f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={api_key}",
            method="POST",
            data={"returnSecureToken": True},
        )
    except _FbAuthError:
        _log_queue.put("[WebRTC] 匿名認証が401。api_key/匿名認証の有効化を確認してください")
        return None
    return result.get("idToken") if result else None


def _reauth(auth: dict) -> bool:
    """auth['token'] を新しいidTokenに更新する。成功でTrue。auth={'api_key','token'}。"""
    tok = _firebase_anon_signin(auth["api_key"])
    if tok:
        auth["token"] = tok
        _log_queue.put_file_only("[WebRTC] トークンを再認証しました")
        return True
    return False


def _fb_get_retry(db_url: str, path: str, auth: dict) -> dict | None:
    """_fb_get の401耐性版。期限切れなら再認証して1回だけリトライ。"""
    try:
        return _fb_get(db_url, path, auth["token"])
    except _FbAuthError:
        if not _reauth(auth):
            return None
        try:
            return _fb_get(db_url, path, auth["token"])
        except _FbAuthError:
            return None


def _fb_put_retry(db_url: str, path: str, data, auth: dict) -> None:
    """_fb_put の401耐性版。期限切れなら再認証して1回だけリトライ。"""
    try:
        _fb_put(db_url, path, data, auth["token"])
        return
    except _FbAuthError:
        if not _reauth(auth):
            return
        try:
            _fb_put(db_url, path, data, auth["token"])
        except _FbAuthError:
            pass


def _fb_delete(db_url: str, path: str, token: str) -> None:
    # Firebase でノード削除は HTTP DELETE。PUT に本文 None を渡すと400になるため専用にする。
    _http_json(f"{db_url}/{path}.json", method="DELETE", token=token)


def _fb_delete_retry(db_url: str, path: str, auth: dict) -> None:
    """_fb_delete の401耐性版。期限切れなら再認証して1回だけリトライ。"""
    try:
        _fb_delete(db_url, path, auth["token"])
        return
    except _FbAuthError:
        if not _reauth(auth):
            return
        try:
            _fb_delete(db_url, path, auth["token"])
        except _FbAuthError:
            pass


def _sse_sessions(payload: dict) -> dict:
    """Firebase SSEイベントのペイロードから {sid: sdata} を抽出する。
    監視ルート rooms/{room}/sessions からの相対 path を解析する:
      path="/"            : data = {sid: sdata, ...}（初回スナップショット/全置換）
      path="/{sid}"       : data = sdata（セッション全体を1回で書いた場合）
      path="/{sid}/offer" : data = offer本体（アプリが offer 子ノードだけを後から
                            書いた場合。Firebaseは"書き込んだ深さ"のpathで通知する）
    先頭セグメントを sid とみなし、残りのセグメントでネストを復元して
    {sid: sdata} に正規化する。以前は2階層以上を捨てていたため、サーバー起動後に
    アプリが書く新規offer(path="/{sid}/offer")を取りこぼしていた。"""
    if not isinstance(payload, dict):
        return {}
    path = payload.get("path", "/")
    data = payload.get("data")
    if data is None:
        return {}
    parts = [p for p in path.split("/") if p]
    if not parts:                       # path="/"
        return data if isinstance(data, dict) else {}
    sid = parts[0]
    # 残りのセグメント（例: ["offer"]）を内側から包んで sdata を復元する。
    sdata = data
    for key in reversed(parts[1:]):
        sdata = {key: sdata}
    return {sid: sdata} if isinstance(sdata, dict) else {}


def _fb_sse_listen(db_url: str, path: str, auth: dict,
                   out_q: asyncio.Queue,
                   loop: asyncio.AbstractEventLoop,
                   stop_fn) -> None:
    """Firebase Realtime Database の SSE ストリームを監視するスレッド関数。
    新しいセッションデータを (sid, sdata) として out_q に送る。
    エラー時は ("__reauth__", None) または ("__error__", msg) を送って終了する。
    ポーリングと異なり変化があったときだけデータが届くためダウンロード量がほぼゼロになる。"""
    url = f"{db_url}/{path}.json?auth={auth['token']}"
    req = urllib.request.Request(url, headers={"Accept": "text/event-stream"})
    try:
        resp = urllib.request.urlopen(req, timeout=65)
    except urllib.error.HTTPError as e:
        sentinel = ("__reauth__", None) if e.code == 401 else ("__error__", f"HTTP {e.code}")
        loop.call_soon_threadsafe(out_q.put_nowait, sentinel)
        return
    except Exception as e:
        loop.call_soon_threadsafe(out_q.put_nowait, ("__error__", str(e)))
        return

    try:
        event_type: str | None = None
        for raw_line in resp:
            if stop_fn():
                return
            line = raw_line.decode("utf-8").rstrip("\r\n")
            if line.startswith("event: "):
                event_type = line[7:].strip()
                continue
            if not line.startswith("data: "):
                continue
            if event_type in (None, "keep-alive"):
                event_type = None
                continue
            if event_type == "cancel":
                loop.call_soon_threadsafe(out_q.put_nowait, ("__error__", "SSEキャンセル"))
                return
            if event_type == "auth_revoked":
                # トークン期限切れ。Firebaseは接続を開いたままkeep-aliveだけ送り続けることがあり、
                # 無視すると「繋がっているのに何も届かない」状態で黙って止まる。張り直させる。
                loop.call_soon_threadsafe(out_q.put_nowait, ("__reauth__", None))
                return
            if event_type in ("put", "patch"):
                try:
                    payload = json.loads(line[6:])
                except json.JSONDecodeError:
                    event_type = None
                    continue
                for sid, sdata in _sse_sessions(payload).items():
                    loop.call_soon_threadsafe(out_q.put_nowait, (sid, sdata))
            event_type = None
    except Exception as e:
        if not stop_fn():
            loop.call_soon_threadsafe(out_q.put_nowait, ("__error__", str(e)))
    finally:
        try:
            resp.close()
        except Exception:
            pass


# Firebase push ID の文字セット（先頭8文字に生成時刻msが48bitで埋まっている）
_PUSH_CHARS = "-0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz"


def _push_id_time_ms(sid: str) -> int | None:
    """Firebase push ID 先頭8文字から生成時刻(ms)を復元する。解析不能なら None。"""
    try:
        t = 0
        for c in sid[:8]:
            t = t * 64 + _PUSH_CHARS.index(c)
        return t
    except ValueError:
        return None


def _offer_is_datachannel_only(offer_sdp) -> bool:
    """offer が DataChannel(m=application) だけか。

    アプリは本の転送に DataChannel しか使わない。映像・音声(m=audio/m=video)を含む
    offer はアプリ以外からのものなので、aiortc のメディア処理（コーデック解析）に
    渡さず捨てる。m= 行が1つも無いもの・文字列でないものも捨てる。
    """
    if not isinstance(offer_sdp, str):
        return False
    mlines = [l.strip() for l in offer_sdp.splitlines() if l.strip().startswith("m=")]
    return bool(mlines) and all(l.startswith("m=application ") for l in mlines)


def _offer_origin(offer_sdp: str) -> str:
    """offer SDP の ICE candidate から接続元を要約（自分のLAN端末か外部かの判別材料）。"""
    pub, lan, mdns = set(), set(), False
    for m in re.finditer(r"candidate:\S+ \d+ \S+ \d+ (\S+) \d+ typ (\w+)", offer_sdp):
        addr = m.group(1)
        if addr.endswith(".local"):       # 近年のWebRTCは host候補をmDNS名で秘匿する
            mdns = True
            continue
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        # プライベート/リンクローカル/ループバックはLAN、それ以外は外部扱い
        # （携帯回線のCGNAT等で is_global が False になる住所も外部として拾うため）
        if ip.is_private or ip.is_link_local or ip.is_loopback:
            lan.add(addr)
        else:
            pub.add(addr)
    parts = []
    if pub:
        parts.append("外部 " + ",".join(sorted(pub)))
    if lan:
        parts.append("LAN " + ",".join(sorted(lan)))
    if mdns and not parts:
        parts.append("LAN(mDNS秘匿)")
    return " / ".join(parts) if parts else "不明"


def _dc_response(req_id: int, status: int, content_type: str, body: bytes) -> bytes:
    """データチャネルレスポンス: [4B header_len][header JSON][body]"""
    header = json.dumps(
        {"id": req_id, "status": status, "content_type": content_type}
    ).encode("utf-8")
    return struct.pack(">I", len(header)) + header + body


# aiortcのSCTP capabilityが maxMessageSize=65536(64KB) 固定のため、
# それを下回るサイズに分割して送る。831KB級の表紙画像などが単発送信で壊れる問題への対策。
_DC_CHUNK_SIZE = 49152  # 48KB: 64KB上限に対し8Bフレームヘッダ＋マージンを確保


def _dc_frames(resp: bytes) -> list[bytes]:
    """_dc_response()の出力を[4B req_id][2B seq][2B total][chunk]の封筒に分割する。"""
    header_len = struct.unpack(">I", resp[:4])[0]
    header = json.loads(resp[4:4 + header_len])
    req_id = header["id"]
    total = max(1, (len(resp) + _DC_CHUNK_SIZE - 1) // _DC_CHUNK_SIZE)
    return [struct.pack(">IHH", req_id, seq, total)
            + resp[seq * _DC_CHUNK_SIZE: (seq + 1) * _DC_CHUNK_SIZE]
            for seq in range(total)]


class _DcSender:
    """1本のデータチャネルへ、複数の返事を分割1つずつ交互に送る。

    以前は返事ごとに全分割を一度に channel.send() していた。チャネルは1本・順序保証
    なので、全冊リスト(/api/books、約1MB=分割20個超)の直後に頼んだ表紙は、リストが
    全部届くまで待たされていた（2026-12-20に検証機で実測。LANでも表紙が約4倍遅く、
    モバイル回線では最初の表紙が1〜3秒空白になる計算）。
    aiortcは送信待ち(bufferedAmount)からSCTP層へ1メッセージずつしか渡さないので、
    送信待ちを分割1つ分以下に保ちながら返事を順番に1分割ずつ積めば、小さい表紙は
    大きな返事の分割の合間に割り込める。アプリは req_id+seq で組み立て直すので
    届く順が混ざってもよい（アプリ側の変更は不要）。
    """

    def __init__(self, channel) -> None:
        self._ch = channel
        self._jobs: collections.deque[collections.deque[bytes]] = collections.deque()
        self._low = asyncio.Event()
        self._task: asyncio.Task | None = None
        channel.bufferedAmountLowThreshold = _DC_CHUNK_SIZE
        channel.on("bufferedamountlow", self._low.set)

    def send(self, resp: bytes) -> None:
        """イベントループ上から呼ぶこと。"""
        self._jobs.append(collections.deque(_dc_frames(resp)))
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        limit = self._ch.bufferedAmountLowThreshold
        while self._jobs:
            if self._ch.readyState != "open":
                self._jobs.clear()
                return
            if self._ch.bufferedAmount > limit:
                # 送信待ちが減って閾値を下回った瞬間に bufferedamountlow が来る。
                # 万一取りこぼしても5秒で見直す（切断の検知も兼ねる）。
                self._low.clear()
                try:
                    await asyncio.wait_for(self._low.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                continue
            job = self._jobs.popleft()
            self._ch.send(job.popleft())
            if job:
                self._jobs.append(job)


def _device_label_for_message(message: bytes | str) -> str:
    """DCリクエストのtokenから端末を逆引きし、接続元ログ用のラベルを返す。"""
    try:
        req = json.loads(message if isinstance(message, str) else message.decode("utf-8"))
        supplied = str(req.get("token", ""))
    except Exception:
        return "解析失敗"
    found = _find_device_by_token(supplied)
    if found:
        did, d = found
        return f"端末「{d.get('name', '?')}」({did[:8]}) として認証成功"
    return "不明なトークンで認証失敗"


def _handle_dc_request(message: bytes | str) -> bytes:
    """JSON形式のリクエストを処理してバイナリレスポンスを返す（同期・ブロッキングOK）。"""
    try:
        req = json.loads(message if isinstance(message, str) else message.decode("utf-8"))
        req_id   = int(req.get("id", 0))
        req_type = req.get("type", "")
        bid      = req.get("bid", "")
        n        = int(req.get("n", 0))
        w        = int(req.get("w", 0))   # >0 ならサムネイル要求
        path     = req.get("path", "")
        supplied = str(req.get("token", ""))
    except Exception as e:
        return _dc_response(0, 400, "application/json",
                            json.dumps({"error": str(e)}).encode())

    # 認証層2: room_idでP2Pが成立しても、承認済み端末トークンが無ければ本を配らない。
    if not _find_device_by_token(supplied):
        return _dc_response(req_id, 401, "application/json",
                            json.dumps({"error": "unauthorized"}).encode())
    try:
        if req_type == "status":
            return _dc_response(req_id, 200, "application/json",
                                json.dumps({"service": "comicserver", "version": "2.0",
                                            # 認証後だけ返す。アプリが「PCサーバーを更新して」を出す材料。
                                            "server_version": APP_VERSION,
                                            # サーバーが見つけた新しい版（無ければ空）。HTTP側と同じ。
                                            "update_available": _update_latest}).encode())

        if req_type == "connection_info":
            return _dc_response(req_id, 200, "application/json",
                                json.dumps(_connection_info()).encode())

        if req_type == "folders":
            subfolders: dict = {}
            direct_books: list = []
            for bid2, info in _books.items():
                rel = info.get("rel", ".")
                if path == "":
                    if rel == ".":
                        direct_books.append({"id": bid2, "title": info["title"]})
                    else:
                        top = rel.split("/")[0]
                        if top not in subfolders:
                            subfolders[top] = {"name": top, "path": top, "count": 0, "ids": []}
                        subfolders[top]["count"] += 1
                        if len(subfolders[top]["ids"]) < 4:
                            subfolders[top]["ids"].append(bid2)
                else:
                    if rel == path:
                        direct_books.append({"id": bid2, "title": info["title"]})
                    elif rel.startswith(path + "/"):
                        rest = rel[len(path) + 1:]
                        sub  = rest.split("/")[0]
                        full = path + "/" + sub
                        if sub not in subfolders:
                            subfolders[sub] = {"name": sub, "path": full, "count": 0, "ids": []}
                        subfolders[sub]["count"] += 1
                        if len(subfolders[sub]["ids"]) < 4:
                            subfolders[sub]["ids"].append(bid2)
            result = {
                "path":    path,
                "folders": sorted(subfolders.values(), key=lambda x: natural_key(x["name"])),
                "books":   sorted(direct_books,        key=lambda b: natural_key(b["title"])),
            }
            return _dc_response(req_id, 200, "application/json",
                                json.dumps(result).encode())

        if req_type == "books":
            items = [{"id": k, "title": v["title"], "rel": v.get("rel", "")}
                     for k, v in sorted(_books.items(),
                         key=lambda x: natural_key(x[1]["title"]))]
            return _dc_response(req_id, 200, "application/json",
                                json.dumps(items).encode())

        if req_type == "book_info":
            info = _books.get(bid)
            if not info:
                return _dc_response(req_id, 404, "application/json", b'"not found"')
            if "pages" not in info:
                info["pages"] = get_page_list(info["path"])
            return _dc_response(req_id, 200, "application/json",
                                json.dumps({"id": bid, "title": info["title"],
                                            "count": len(info["pages"])}).encode())

        if req_type == "cover":
            data = _cover_get(bid)
            if data:
                return _dc_response(req_id, 200, "image/jpeg", data)
            info = _books.get(bid)
            if not info:
                return _dc_response(req_id, 404, "application/json", b'"not found"')
            if "pages" not in info:
                info["pages"] = get_page_list(info["path"])
            if not info["pages"]:
                return _dc_response(req_id, 200, "image/jpeg", _placeholder_jpeg())
            raw = read_raw_image(info["path"], info["pages"][0])
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            img.thumbnail((COVER_W, COVER_H), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=80)
            cover = buf.getvalue()
            _cover_put(bid, cover)
            return _dc_response(req_id, 200, "image/jpeg", cover)

        if req_type == "page":
            info = _books.get(bid)
            if not info:
                return _dc_response(req_id, 404, "application/json", b'"not found"')
            if "pages" not in info:
                info["pages"] = get_page_list(info["path"])
            pages = info["pages"]
            if n < 0 or n >= len(pages):
                return _dc_response(req_id, 404, "application/json",
                                    json.dumps({"error": f"page {n} out of range"}).encode())
            if 0 < w <= THUMB_W_MAX:     # フィルムストリップ用サムネイル
                return _dc_response(req_id, 200, "image/jpeg",
                                    _page_thumb_bytes(bid, info, n, w))
            cache_path = _page_cache_path(bid, n)
            if cache_path.exists():
                try:
                    return _dc_response(req_id, 200, "image/jpeg", cache_path.read_bytes())
                except OSError:
                    pass
            raw  = read_raw_image(info["path"], pages[n])
            jpeg = resize_jpeg(raw)
            _page_cache_put(cache_path, jpeg)
            return _dc_response(req_id, 200, "image/jpeg", jpeg)

        return _dc_response(req_id, 400, "application/json",
                            json.dumps({"error": f"unknown type: {req_type}"}).encode())
    except Exception as e:
        return _dc_response(req_id, 500, "application/json",
                            json.dumps({"error": str(e)}).encode())


async def _run_peer_async(session_id: str, offer_sdp: str,
                          db_url: str, room_id: str, auth: dict,
                          loop: asyncio.AbstractEventLoop) -> None:
    """1セッション分のWebRTC接続を確立してデータチャネルを処理する。"""
    from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration, RTCIceServer  # type: ignore

    stun = _config.get("stun_servers", ["stun:stun.l.google.com:19302"])
    ice_servers = [RTCIceServer(urls=stun)]
    turn = _config.get("turn", {})
    if turn.get("url"):
        ice_servers.append(RTCIceServer(
            urls=[turn["url"]],
            username=turn.get("username", ""),
            credential=turn.get("credential", ""),
        ))
    pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_servers))
    _active_peers[session_id] = pc

    try:
        # offer SDPにICE候補が埋め込み済み（アプリ側が非トリクルで送る）
        await pc.setRemoteDescription(
            RTCSessionDescription(sdp=offer_sdp, type="offer"))

        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # ICE収集完了を最大10秒待つ
        for _ in range(100):
            if pc.iceGatheringState == "complete":
                break
            await asyncio.sleep(0.1)

        # AnswerをFirebase に書く（ICEはSDP埋め込み済みなので追記不要）
        await loop.run_in_executor(None, lambda: _fb_put_retry(
            db_url, f"rooms/{room_id}/sessions/{session_id}/answer",
            {"sdp": pc.localDescription.sdp, "type": "answer"}, auth,
        ))
        _log_queue.put_file_only(f"[WebRTC] Answer送信完了: {session_id[:8]}")

        # データチャネルを待つ
        dc_ready = asyncio.Event()

        @pc.on("datachannel")
        def on_datachannel(channel):
            # 繋がった事実は画面に1行だけ出したい。ここではまだ相手が分からないので
            # ファイルに留め、端末名の分かる下の行（最初のリクエストで出る）を画面へ出す。
            _log_queue.put_file_only(f"[WebRTC] P2P接続確立: {session_id[:8]}")
            dc_ready.set()
            device_logged = False
            sender = _DcSender(channel)

            @channel.on("message")
            def on_message(message):
                async def _process():
                    nonlocal device_logged
                    try:
                        resp = await loop.run_in_executor(None, _handle_dc_request, message)
                        sender.send(resp)
                    except Exception as e:
                        _log_queue.put(f"[WebRTC] DCエラー: {e}")
                        return
                    if not device_logged:
                        device_logged = True
                        # P2Pが繋がったことを画面に出す唯一の行（1接続につき1回）。
                        # 誰が繋いだのかが分かるのはここだけなので、これは画面に残す。
                        _log_queue.put(
                            f"[WebRTC] P2P接続: {_device_label_for_message(message)}"
                        )
                asyncio.create_task(_process())

        try:
            await asyncio.wait_for(dc_ready.wait(), timeout=30)
        except asyncio.TimeoutError:
            _log_queue.put(f"[WebRTC] タイムアウト: {session_id[:8]}")
            return

        # 接続が切れるまで維持
        while pc.connectionState not in ("failed", "closed", "disconnected"):
            await asyncio.sleep(5)

    except Exception as e:
        _log_queue.put(f"[WebRTC] ピアエラー ({session_id[:8]}): {e}")
    finally:
        await pc.close()
        _active_peers.pop(session_id, None)
        try:
            await loop.run_in_executor(None, lambda: _fb_delete_retry(
                db_url, f"rooms/{room_id}/sessions/{session_id}", auth,
            ))
        except Exception:
            pass


def _signaling_beat(stage: str) -> None:
    """見張り用の生存印。stage は固まった時に「どこで止まったか」をログに出すため。"""
    global _signaling_heartbeat, _signaling_stage
    _signaling_heartbeat = time.monotonic()
    _signaling_stage = stage


async def _signaling_loop_async(api_key: str, db_url: str, room_id: str, gen: int = 0) -> None:
    """Firebase SSE ストリームで新セッションを監視し _run_peer_async をタスク起動する。
    ポーリング(3秒ごと全量GET)を廃止し変化時のみデータが届く方式に変更。
    Firebase ダウンロード量をほぼゼロに抑えられる。"""
    loop = asyncio.get_event_loop()

    def alive() -> bool:
        # 見張りが張り直した後は古い世代のループとして静かに抜ける（二重応答の防止）
        return _signaling_running and gen == _signaling_gen

    _signaling_beat("Firebase認証中")
    token = await loop.run_in_executor(None, lambda: _firebase_anon_signin(api_key))
    if not token:
        _log_queue.put("[WebRTC] Firebase認証失敗")
        return
    # 全Firebase呼び出しで共有する認証状態。401検知時に token が更新され全員に反映される
    auth = {"api_key": api_key, "token": token}
    global _signaling_auth
    _signaling_auth = auth   # 終了時の presence 削除で参照する

    _signaling_beat("presence書き込み中")
    await loop.run_in_executor(None, lambda: _fb_put_retry(
        db_url, f"rooms/{room_id}/presence", {"host": True}, auth,
    ))
    _log_queue.put("[WebRTC] Firebase接続完了。セッション待機中...")

    known: set[str] = set()
    # 実時間ベースで期限前に先回り更新（PCスリープ後もズレない。万一切れても下のretryが拾う）
    next_refresh = time.time() + 3300   # 有効期限1時間の5分前

    while alive():
        # トークン先回り更新
        if time.time() >= next_refresh:
            _signaling_beat("トークン更新中")
            ok = await loop.run_in_executor(None, lambda: _reauth(auth))
            next_refresh = time.time() + (3300 if ok else 60)

        out_q: asyncio.Queue = asyncio.Queue()
        sse_done = asyncio.Event()
        conn_stop = threading.Event()   # この接続だけを畳む合図（トークン更新のための張り直し）

        def _sse_thread(q=out_q, done=sse_done, stop=conn_stop):
            try:
                _fb_sse_listen(
                    db_url, f"rooms/{room_id}/sessions", auth, q, loop,
                    lambda: stop.is_set() or not alive(),
                )
            finally:
                loop.call_soon_threadsafe(done.set)

        # 専用のデーモンスレッドで回す。ここを loop.run_in_executor(None, ...) にすると
        # 既定エグゼキュータ(ThreadPoolExecutor)のワーカーで動くことになるが、
        # そのワーカーは非デーモンで、concurrent.futures がインタプリタ終了時に
        # atexitフックで全ワーカーをjoinする。_fb_sse_listenはSSEの読み込みで
        # 最大65秒ブロックし、しかも再接続ループで回り続けるため、joinが終わらず
        # 「ウィンドウは閉じたのにプロセスが死なない」ゾンビ化を招いていた。
        # (この待ちは threading.enumerate() に非デーモンとして現れないため気づきにくい)
        threading.Thread(target=_sse_thread, daemon=True).start()

        reauth_needed = False
        while alive() and not sse_done.is_set():
            _signaling_beat("セッション待受中")
            if time.time() >= next_refresh:
                # SSEのURLに埋めたトークンは1時間で切れる。接続が長生きしても切れる前に
                # 新しいトークンで張り直す（切れた接続は何も届けないまま生き続けることがある）。
                conn_stop.set()
                break
            try:
                sid, sdata = await asyncio.wait_for(out_q.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            if sid == "__reauth__":
                _log_queue.put_file_only("[WebRTC] Firebase token期限切れ、再認証中...")
                reauth_needed = True
                break
            if sid == "__error__":
                _log_queue.put(f"[WebRTC] シグナリングエラー: {sdata}")
                break

            if sid in known or not alive():
                continue
            if not (isinstance(sdata, dict) and sdata.get("offer") and not sdata.get("answer")):
                continue

            known.add(sid)
            offer_sdp = sdata["offer"].get("sdp", "")
            # サーバー停止中にアプリが書いた古いoffer(ゾンビ)は応答せず破棄する。
            ts = _push_id_time_ms(sid)
            if ts is not None and time.time() * 1000 - ts > 90_000:
                _log_queue.put_file_only(f"[WebRTC] 古いセッションを破棄: {sid[:8]}")
                _signaling_beat("古いセッション削除中")
                await loop.run_in_executor(None, lambda s=sid: _fb_delete_retry(
                    db_url, f"rooms/{room_id}/sessions/{s}", auth))
                continue
            # 映像・音声を含む offer はアプリのものではない → 応答せず破棄する。
            if not _offer_is_datachannel_only(offer_sdp):
                _log_queue.put(f"[WebRTC] 映像/音声を含むofferを拒否: {sid[:8]}")
                _signaling_beat("不正offer削除中")
                await loop.run_in_executor(None, lambda s=sid: _fb_delete_retry(
                    db_url, f"rooms/{room_id}/sessions/{s}", auth))
                continue
            _log_queue.put_file_only(
                f"[WebRTC] 新セッション: {sid[:8]}  接続元: {_offer_origin(offer_sdp)}")
            asyncio.create_task(
                _run_peer_async(sid, offer_sdp, db_url, room_id, auth, loop)
            )

        _signaling_beat("SSE終了待ち")
        await sse_done.wait()  # SSEスレッドの終了を待ってから再接続（keep-aliveが来れば30秒程度）

        if not alive():
            break
        if reauth_needed:
            _signaling_beat("再認証中")
            if await loop.run_in_executor(None, lambda: _reauth(auth)):
                next_refresh = time.time() + 3300
            else:
                await asyncio.sleep(60)
        elif not conn_stop.is_set():
            await asyncio.sleep(3)  # 切断後、短い待機を入れてから再接続


def _signaling_thread_main(gen: int = 0) -> None:
    """シグナリングスレッドのエントリーポイント。
    設定不備（Firebase未設定/aiortc無し/room_id無し）は直らないので _signaling_running を
    落として見張りにも諦めさせる。それ以外の終わり方（認証失敗・例外）は見張りが張り直す。"""
    global _signaling_running

    fb = _fb_cfg()
    if not fb:
        _log_queue.put("[WebRTC] Firebase未設定のためP2Pシグナリングを無効化します")
        _signaling_running = False
        return

    try:
        import aiortc  # noqa: F401 — インストール確認
    except ImportError:
        _log_queue.put("[WebRTC] aiortcがインストールされていません。pip install aiortc を実行してください。")
        _signaling_running = False
        return

    api_key = fb["api_key"]
    db_url  = fb["database_url"].rstrip("/")
    room_id = _config.get("room_id", "")
    if not room_id:
        _log_queue.put("[WebRTC] room_id未設定")
        _signaling_running = False
        return

    _log_queue.put_file_only(f"[WebRTC] シグナリング開始 (room: {room_id[:8]}…)")
    # 世代ごとに新しいイベントループ（＝新しい既定エグゼキュータ）で回す。固まった世代の
    # ワーカーを使い切っていても、張り直した世代は巻き込まれない。
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_signaling_loop_async(api_key, db_url, room_id, gen))
        if _signaling_running and gen == _signaling_gen:
            _log_queue.put("[WebRTC] シグナリングが終了しました（見張りが張り直します）")
    except Exception as e:
        _log_queue.put(f"[WebRTC] シグナリング終了: {type(e).__name__}: {e}")
    finally:
        try:
            loop.close()
        except Exception:
            pass


def _spawn_signaling_thread() -> None:
    global _signaling_gen, _signaling_thread
    _signaling_gen += 1
    _signaling_beat("起動中")
    t = threading.Thread(target=_signaling_thread_main, args=(_signaling_gen,), daemon=True)
    _signaling_thread = t
    t.start()


def _signaling_watchdog() -> None:
    """シグナリング待受を見張り、スレッドが死んだ/固まったら張り直す。
    張り直しは60秒→最大10分の間隔を空ける（ネットワーク断の最中に連打しない）。"""
    backoff = SIGNALING_BACKOFF_MIN
    next_try = 0.0
    healthy_since = time.monotonic()
    while True:
        time.sleep(30)
        if not _signaling_running:
            continue
        now = time.monotonic()
        t = _signaling_thread
        age = now - _signaling_heartbeat
        if t is None or not t.is_alive():
            reason = "停止していました"
        elif age > SIGNALING_STALL_SECONDS:
            reason = f"「{_signaling_stage}」のまま{int(age)}秒応答しません"
        else:
            if now - healthy_since > 1800:
                backoff = SIGNALING_BACKOFF_MIN  # 30分健全なら間隔を戻す
            continue
        healthy_since = now
        if now < next_try:
            continue
        _log_queue.put(f"[WebRTC] 見張り: シグナリング待受が{reason}。張り直します")
        try:
            _spawn_signaling_thread()
        except Exception as e:
            _log_queue.put(f"[WebRTC] 見張り: 張り直しに失敗: {e}")
        next_try = now + backoff
        backoff = min(backoff * 2, SIGNALING_BACKOFF_MAX)


def start_webrtc_signaling() -> None:
    """WebRTCシグナリングスレッドを起動（多重起動防止）。見張りも1回だけ起動する。"""
    global _signaling_running, _signaling_watchdog_started
    if _signaling_running:
        return
    _signaling_running = True
    _spawn_signaling_thread()
    if not _signaling_watchdog_started:
        _signaling_watchdog_started = True
        threading.Thread(target=_signaling_watchdog, daemon=True).start()


# ─── IPv6監視 + UPnP + Firebase登録 ──────────────────────────────────────────
def _upnp_ssdp_discover(
    service_type: str = "urn:schemas-upnp-org:service:WANIPv6FirewallControl:1",
    timeout: float = 2.0,
) -> str:
    """SSDP M-SEARCH で指定サービス（既定: WANIPv6FirewallControl:1）に対応したルーターを探す。
    見つかれば device description の URL を返す。見つからなければ空文字。"""
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        f"ST: {service_type}\r\n"
        "\r\n"
    ).encode()
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.settimeout(timeout)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        # 複数NIC環境（VirtualBox/Hyper-V/WSL等の仮想アダプタ）では、マルチキャストが
        # 既定で別IF（169.254や192.168.56等）から出てルーターに届かないことがある。
        # 既定ルートのLAN IFを明示してそこから送受信する。
        try:
            lan_ip = get_local_ip()
            if lan_ip and not lan_ip.startswith("169.254"):
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                socket.inet_aton(lan_ip))
                sock.bind((lan_ip, 0))
        except OSError:
            pass
        try:
            sock.sendto(msg, ("239.255.255.250", 1900))
            while True:
                try:
                    data, _ = sock.recvfrom(65507)
                    for line in data.decode(errors="replace").split("\r\n"):
                        if line.upper().startswith("LOCATION:"):
                            return line.split(":", 1)[1].strip()
                except OSError:
                    break
        finally:
            sock.close()
    except Exception:
        pass
    return ""


def _upnp_get_control_url(
    location: str, service_match: str = "WANIPv6FirewallControl",
) -> tuple[str, str, str]:
    """device description XML から service_match を含むサービスの controlURL を取得する。
    戻り値: (control_url, base_url, service_type)。失敗時は3つとも空文字。"""
    import urllib.request as _ur
    import xml.etree.ElementTree as ET
    try:
        with _ur.urlopen(location, timeout=5) as r:
            xml_data = r.read()
    except Exception:
        return "", "", ""
    # http://host:port 部分を base_url として確保
    parts = location.split("/")
    base_url = "/".join(parts[:3])
    try:
        root = ET.fromstring(xml_data)
    except ET.ParseError:
        return "", "", ""
    # UPnP device description は namespace を使うので tag を部分一致で探す
    for elem in root.iter():
        tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
        if tag == "service":
            stype, ctrl = "", ""
            for child in elem:
                ctag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
                if ctag == "serviceType":
                    stype = child.text or ""
                elif ctag == "controlURL":
                    ctrl = child.text or ""
            if service_match in stype and ctrl:
                return ctrl, base_url, stype
    return "", "", ""


def _upnp_add_pinhole(base_url: str, ctrl_path: str, ipv6: str, port: int) -> None:
    """WANIPv6FirewallControl:1 の AddPinhole SOAP アクションを実行する。"""
    import urllib.request as _ur
    url = base_url + ctrl_path if ctrl_path.startswith("/") else base_url + "/" + ctrl_path
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
        ' s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        '<u:AddPinhole xmlns:u="urn:schemas-upnp-org:service:WANIPv6FirewallControl:1">'
        "<NewRemoteHost></NewRemoteHost>"
        "<NewRemotePort>0</NewRemotePort>"
        f"<NewInternalClient>{ipv6}</NewInternalClient>"
        f"<NewInternalPort>{port}</NewInternalPort>"
        "<NewProtocol>TCP</NewProtocol>"
        "<NewLeaseTime>3600</NewLeaseTime>"
        "</u:AddPinhole>"
        "</s:Body>"
        "</s:Envelope>"
    ).encode()
    req = _ur.Request(
        url, data=body,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": '"urn:schemas-upnp-org:service:WANIPv6FirewallControl:1#AddPinhole"',
        },
    )
    with _ur.urlopen(req, timeout=5) as r:
        r.read()


def _upnp_open_ipv6(ipv6: str, port: int) -> bool:
    """純PythonでUPnP IGD2 AddPinholeを実行しルーターのIPv6 FWを自動開放する。
    外部ライブラリ不要（Python標準ライブラリのみ）。
    ルーター非対応でも失敗を無視してサーバーは動き続ける。"""
    try:
        location = _upnp_ssdp_discover()
        if not location:
            _log_queue.put("[IPv6] UPnP: IPv6ファイアウォール制御対応ルーターが見つかりません")
            return False
        ctrl, base, _ = _upnp_get_control_url(location)
        if not ctrl:
            _log_queue.put("[IPv6] UPnP: ルーターがIPv6ピンホールに非対応です")
            return False
        _upnp_add_pinhole(base, ctrl, ipv6, port)
        _log_queue.put(f"[IPv6] UPnP: TCPポート {port} を自動開放しました")
        return True
    except Exception as e:
        _log_queue.put(f"[IPv6] UPnP: 失敗 ({e})")
        return False


# ─── IPv4 UPnPポート開放（PPPoE等でグローバルIPv4を持つ回線向け） ───────────────────
_external_ipv4: str = ""                      # 直近に確認したグローバルIPv4（connection-infoで公開）
_external_ipv4_port: int = 0                  # UPnPで開けた外部ポート（内部ポートと異なる場合あり。0=未開放）
_upnp_v4: dict = {"url": "", "stype": ""}     # 探索済みWAN接続サービスのキャッシュ（再SSDP回避）
_upnp_cleanup_done: bool = False              # 起動後1回限りの古いArcHiveマッピング削除が済んだか
# 起動後1回だけ「残っている期限付きの登録を無期限へ書き換える」のを済ませたか。
# 前の版（毎分延長していた版）やクラッシュが残した期限付きの行は、もう延長しないので
# 黙って切れる。切れてから入れ直しても直るが、その数十秒は外から繋がらないので、
# 最初に書き換えてしまう。1プロセス1回に限っているのは、リース0を無視して期限を
# 付け続けるルーターがあっても毎分書くことにならないようにするため。
_upnp_lease_fixed: bool = False
# 転送はリース0（無期限）で一度だけ登録する。毎分の延長をやめたのは、延長そのものが
# ルーターの表から行を消す原因側だったから。MovieServer側の実測（2026-12-06）では、
# 無期限で置いて一切触らない行は8時間半で一度も欠けず、同じ時間に入れ直している行は
# MovieServerが15回、ArcHiveの2行が6回/5回消えた。期限の残りが606秒あると答えた20秒後に
# 同じ内容の再Addが718で断られ、その20秒後に行が消えたのも観測している。
# つまりこの表は「読むのは安全、書くと揺れる」。だから書くのは(1)新しく登録する時
# (2)ルーターが「その登録は無い」と明言した時 (3)起動後1回の無期限への書き換え、だけ。
# 無期限で残る穴は、サーバー停止・アプリ終了（_upnp_close_ipv4）と
# アンインストール（--uninstall-cleanup）で自分で消す。
#
# 下は「無期限を受け付けないルーター」向けの保険。その機種に限っては延長が要るので、
# _upnp_lease_only が立っている間だけ従来どおり毎分入れ直す（消滅の危険は承知のうえで、
# 延長しなければ必ず切れるので仕方がない）。
_UPNP_FALLBACK_LEASE = 3600
_upnp_lease_only: bool = False      # ルーターが無期限を断ったので期限付きで登録中（毎分延長する）
_upnp_lock = threading.Lock()       # 開放（監視スレッド）と後始末（停止・終了時）がすれ違わないように
_http_conn_log: dict[tuple[str, str], str] = {}   # (IP, 端末名) → 直前の接続種別（変わった時だけログ）
_ext_hit_log: dict[str, float] = {}          # 外部IP → 最後に「到達」を書いた時刻（time.monotonic）
_EXT_HIT_LOG_INTERVAL = 60.0                 # 同じ端末は60秒に1行まで（pingで埋め尽くさない）


def _is_global_ipv4(ip: str) -> bool:
    """グローバル（外部到達可能）なIPv4か。プライベート/CGN(100.64/10)/ループバック等はFalse。"""
    try:
        return ipaddress.IPv4Address(ip).is_global
    except Exception:
        return False


def _upnp_fault(resp: str):
    """SOAPレスポンスがUPnPエラー（フォルト）なら (errorCode, errorDescription) を返す。
    正常レスポンスなら None。"""
    # ルーターは <errorCode xmlns="">714</errorCode> のように属性付きで返すことがある
    m = re.search(r"<errorCode[^>]*>(\w+)</errorCode>", resp)
    if not m:
        return None
    d = re.search(r"<errorDescription[^>]*>(.*?)</errorDescription>", resp)
    return (m.group(1), (d.group(1).strip() if d else ""))


def _upnp_soap(url: str, service_type: str, action: str, body_args: str = "") -> str:
    """指定 controlURL に SOAP アクションを投げ、レスポンス本文を返す。
    UPnPはエラーをHTTP 500＋SOAPフォルト本文（<errorCode>）で返すため、
    500時も例外にせず本文を返す（呼び出し側は _upnp_fault でコードを判定する）。"""
    import urllib.request as _ur
    import urllib.error as _ue
    body = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"'
        ' s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="{service_type}">{body_args}</u:{action}>'
        "</s:Body></s:Envelope>"
    ).encode()
    req = _ur.Request(
        url, data=body,
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service_type}#{action}"',
        },
    )
    try:
        with _ur.urlopen(req, timeout=5) as r:
            return r.read().decode("utf-8", "replace")
    except _ue.HTTPError as e:
        # SOAPフォルトは HTTP 500 + 本文で返る。本文を読めればエラーコードを拾える
        try:
            return e.read().decode("utf-8", "replace")
        except Exception:
            return f"<errorCode>HTTP{e.code}</errorCode>"
    except OSError:
        # タイムアウト・接続拒否など。空文字＝「ルーターが答えなかった」の印。
        # 例外として投げ上げると1回の取りこぼしで外部IPv4を失ったことにされてしまう。
        return ""


def _upnp_discover_wan_ipv4() -> tuple[str, str]:
    """ルーターのIPv4 WAN接続サービスを探す。戻り値: (control_url, service_type)。失敗時は両方空文字。
    サービス単位の検索(PPP→IP)を先に試し、ダメならIGDデバイスを取得してXMLから探す。"""
    attempts = [
        ("urn:schemas-upnp-org:service:WANPPPConnection:1", "WANPPPConnection"),
        ("urn:schemas-upnp-org:service:WANIPConnection:1",  "WANIPConnection"),
        ("urn:schemas-upnp-org:device:InternetGatewayDevice:1", "WANPPPConnection"),
        ("urn:schemas-upnp-org:device:InternetGatewayDevice:1", "WANIPConnection"),
    ]
    for st, match in attempts:
        location = _upnp_ssdp_discover(st)
        if not location:
            continue
        ctrl, base, stype = _upnp_get_control_url(location, match)
        if ctrl:
            url = base + ctrl if ctrl.startswith("/") else base + "/" + ctrl
            return url, stype
    return "", ""



def _pcp_gateway_ip(control_url: str) -> str:
    """UPnP controlURL（例: http://192.168.1.1:49000/...）からルーターのIPv4アドレスを抽出する。"""
    try:
        from urllib.parse import urlparse
        host = urlparse(control_url).hostname or ""
        # IPv4かどうか簡易チェック（IPv6リテラルは除外）
        socket.inet_aton(host)
        return host
    except Exception:
        return ""


def _pcp_map(gateway_ip: str, internal_ip: str, internal_port: int,
             lifetime: int = 7200) -> tuple[str, int]:
    """PCP (RFC 6887) MAP opcode でルーターにTCPポートマッピングを要求する。
    suggested_external_port=0 にすることでルーターが MAP-E 許可帯から自動選択して返す。
    UPnP AddPortMapping が全ポート 718 (ConflictInMappingEntry) になる新規MAP-Eユーザーへの対応。
    戻り値: (assigned_ext_ip, assigned_ext_port)。失敗は ("", 0)。"""
    PCP_PORT = 5351
    OPCODE_MAP = 1
    PROTO_TCP = 6

    # クライアント IP を IPv4-mapped IPv6 形式 (::ffff:x.x.x.x) に変換
    try:
        client_ip128 = b'\x00' * 10 + b'\xff\xff' + socket.inet_aton(internal_ip)
    except OSError:
        return ("", 0)

    nonce = os.urandom(12)

    # Common Request Header (24 bytes): version | R=0|opcode | reserved(2) | lifetime(4) | client_ip(16)
    header = struct.pack("!BBHI16s", 2, OPCODE_MAP, 0, lifetime, client_ip128)
    # MAP Opcode Request (36 bytes): nonce(12) | protocol(1) | reserved(3) | int_port(2) | sug_ext_port(2) | sug_ext_ip(16)
    map_body = struct.pack(
        "!12sB3sHH16s",
        nonce, PROTO_TCP, b'\x00\x00\x00',
        internal_port,
        0,              # suggested_external_port=0 → ルーターが許可帯から選ぶ
        b'\x00' * 16,  # suggested_external_ip=all-zero → ルーターが選ぶ
    )
    request = header + map_body  # 60 bytes

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(3.0)
    try:
        sock.sendto(request, (gateway_ip, PCP_PORT))
        data, _ = sock.recvfrom(1100)
    except (socket.timeout, OSError):
        return ("", 0)
    finally:
        sock.close()

    if len(data) < 60:
        return ("", 0)

    # Response header: version(0) | R=1|opcode(1) | reserved(2) | result_code(3) | lifetime(4-7) | epoch(8-11) | reserved(12-23)
    version = data[0]
    r_opcode = data[1]   # MAP response: R=1(bit7) | opcode=1 → 0x81
    result_code = data[3]
    if version != 2 or r_opcode != 0x81 or result_code != 0:
        return ("", 0)

    # MAP Opcode Response at offset 24: nonce(12) | proto(1) | reserved(3) | int_port(2) | ext_port(2) | ext_ip(16)
    resp_nonce = data[24:36]
    if resp_nonce != nonce:  # nonce不一致は他クライアントのレスポンスか改ざん
        return ("", 0)

    assigned_ext_port = struct.unpack_from("!H", data, 42)[0]
    assigned_ext_ip_raw = data[44:60]

    if assigned_ext_port == 0:
        return ("", 0)

    # IPv4-mapped IPv6 (::ffff:x.x.x.x) を IPv4文字列に変換
    if assigned_ext_ip_raw[:12] == b'\x00' * 10 + b'\xff\xff':
        try:
            ext_ip = socket.inet_ntoa(assigned_ext_ip_raw[12:])
        except OSError:
            ext_ip = ""
    else:
        try:
            ext_ip = socket.inet_ntop(socket.AF_INET6, assigned_ext_ip_raw)
        except OSError:
            ext_ip = ""

    return (ext_ip, assigned_ext_port)


# ポートマッピングの説明文。「:内部ポート」を付けて登録し、ルーター上で自分の登録を見分ける印にする。
# PC版/NAS版/MovieServerで別の名前にする（取り合い判定と候補ポートのずらしに使う）。
_UPNP_MAP_DESC = "ArcHive"

# ── 取り合い防止のための状態（MovieServer movie_server/upnp.py deaf5d3 から移植） ──
# 同一LANに別のサーバー（PC版/NAS版/審査用サーバー/MovieServer）が居ると、同じ外部ポートを
# 互いに登録し直して取り合いになり、外から見える転送先が数分おきに入れ替わる。
# AddPortMappingの成功や718(衝突)を「開いている」と受け取るだけでは、ルーター上の転送先が
# 他人に向いていることに気付けない。そこで照会で転送先の内部IP/ポート/説明文まで照合し
# （_owner）、他人のものなら奪わずに別ポートへ移る（_upnp_abandoned に記録して二度と戻らない）。
_upnp_abandoned: set = set()        # 他の機器/アプリのものだと判明した外部ポート
_upnp_last_conflict_note: str = ""  # 「他人に占有されている」ログの重複抑止
_upnp_last_fail_note: str = ""      # 「開けなかった」ログの重複抑止（60秒ごとに同じ行を出さない）
# 直近のサイクルで「今のポートを維持できた」と言えなかった連続回数。ルーターのUPnPは一時的に
# 答えが狂うことがあり（PR-400NEは登録済みの転送を照会で見失い、直後のAddは718を返す）、
# その一瞬で別ポートへ移ると伝言板が書き換わり、外出先のアプリが古いポートを握ったまま繋がらなくなる。
_upnp_fail_streak: int = 0
_UPNP_GRACE_CYCLES = 5              # 監視は60秒間隔なので約5分は今のポートを据え置く
_upnp_ever_opened: bool = False     # このプロセスで一度でもUPnPで開けたか（MAP-E探索の要否判断）
_upnp_probe_cooldown_until: float = 0.0  # PCP/ポート帯スキャンを控える時刻（ルーターへの連打防止）
_UPNP_PROBE_COOLDOWN = 1800


def _upnp_g1(resp: str, name: str) -> str:
    """SOAPレスポンスから要素の値を1つ取り出す。無ければ空文字。"""
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", resp, re.S)
    return m.group(1).strip() if m else ""


def _upnp_host_offset(internal_ip: str, port: int) -> int:
    """高位フォールバック候補を製品/機器ごとにずらすための値（0〜15999）。
    以前は全製品・全機器が同じ式(49152+port%16000)で同じ候補を選び、最初から同じ外部ポートを
    取り合っていた。説明文(製品)・内部IP・内部ポートから決まるので、同じ機器では毎回同じ値になる。"""
    h = hashlib.sha1(f"{_UPNP_MAP_DESC}|{internal_ip}|{port}".encode()).digest()
    return int.from_bytes(h[:4], "big") % 16000


def _upnp_mape_slots(internal_ip: str, port: int):
    """MAP-E(OCNバーチャルコネクト等)の許可帯の中で、製品/機器ごとにずらした位置を返す。
    戻り値: (下位4bit m, ブロック番号のリスト[4個])。外部ポート = ブロック*1024 + 残余先頭 + m。
    以前は全製品が「ブロック49・残余先頭そのまま」を狙ったので、PC版/審査用/NAS版が
    同じ外部ポート(例: 50688)に集まり、片方の転送を上書きしたまま気づかない事故が起きた。"""
    h = int.from_bytes(hashlib.sha1(
        f"{_UPNP_MAP_DESC}|{internal_ip}|{port}|mape".encode()).digest()[:8], "big")
    m = h % 16
    x = h >> 4
    blocks: list = []
    while len(blocks) < 4:
        b = 32 + x % 32   # 32768〜65535 の範囲に置く
        x >>= 5
        if b not in blocks:
            blocks.append(b)
    return m, blocks


def _upnp_open_ipv4(internal_ip: str, port: int) -> str:
    """UPnP IGD(v1) でIPv4ポートを自動開放し、ルーターのグローバルIPv4を返す。
    グローバルIPv4が無い（CGN/MAP-E回線）・ルーター非対応・設定OFF なら空文字。
    毎回呼ぶのは転送が消えていないかを読んで確かめるためで、登録は無期限なので書き直さない。
    失敗してもサーバーは動き続ける。

    照会（GetSpecific/表の列挙）の役目は2つだけ。「別の機器/アプリに取られていないか」と
    「ルーターが本当にその登録を持っていないか」。持っている（mine）なら何も書かない。
    答えが無い（unknown）時も書かない。PR-400NEは登録済みの転送を照会で見失うことがあり、
    それを「ポートを失った」と受け取って書きに行くと、自分で消滅を呼び込むうえ、
    外部ポートが数分おきに入れ替わって外出先のアプリが追従できなくなる。"""
    global _external_ipv4, _external_ipv4_port, _upnp_lease_fixed, _upnp_last_conflict_note
    global _upnp_fail_streak, _upnp_ever_opened, _upnp_probe_cooldown_until, _upnp_last_fail_note
    if not _config.get("upnp_ipv4_open", True) or _support_state.get("blocked"):
        # 設定でOFFにされた／安全装置が働いた。開けていた転送があれば消す
        # （以前はOFFにしてもルーターに穴が残った）。呼び出し元が _upnp_lock を持っている。
        if _upnp_v4.get("mapped"):
            _upnp_release_mapping()
        _external_ipv4 = ""
        _external_ipv4_port = 0
        return ""
    try:
        if not _upnp_v4["url"]:
            url, stype = _upnp_discover_wan_ipv4()
            if not url:
                msg = "[IPv4] UPnP: IPv4ポート開放対応ルーターが見つかりません"
                if msg != _upnp_last_fail_note:
                    _upnp_last_fail_note = msg
                    _log_queue.put(msg)
                _upnp_fail_streak += 1
                if _external_ipv4_port and _upnp_fail_streak <= _UPNP_GRACE_CYCLES:
                    return _external_ipv4  # SSDPの取りこぼし。今の経路は維持する
                _external_ipv4 = ""
                _external_ipv4_port = 0
                return ""
            _upnp_v4["url"], _upnp_v4["stype"] = url, stype
        url, stype = _upnp_v4["url"], _upnp_v4["stype"]
        resp = _upnp_soap(url, stype, "GetExternalIPAddress")
        fault = _upnp_fault(resp)
        if not resp or fault:
            # ルーターが答えない/断った。今動いている経路を捨てる理由にはしないので、
            # 猶予のうちはそのまま維持する（捨てると伝言板からIPv4が消え、外出先のアプリが
            # 直結をあきらめてしまう）。
            _upnp_fail_streak += 1
            if _external_ipv4_port and _upnp_fail_streak <= _UPNP_GRACE_CYCLES:
                if _upnp_fail_streak == 2:  # 1回きりの取りこぼしはログに出さない
                    why = f"拒否されました (code={fault[0]} {fault[1]})" if fault else "応答がありません"
                    _log_queue.put(f"[IPv4] UPnP: ルーターへの外部IP問い合わせに{why}。"
                                   f"最大{_UPNP_GRACE_CYCLES}回ぶん（約{_UPNP_GRACE_CYCLES}分）今の経路を維持します")
                return _external_ipv4
            msg = (f"[IPv4] UPnP: 外部IP取得を拒否されました (code={fault[0]} {fault[1]})" if fault
                   else "[IPv4] UPnP: ルーターが外部IPの問い合わせに応答しません")
            if msg != _upnp_last_fail_note:
                _upnp_last_fail_note = msg
                _log_queue.put(msg)
            if not resp:
                _upnp_v4["url"] = ""  # controlURLが変わった可能性に備えて次回は再探索
            _external_ipv4 = ""
            _external_ipv4_port = 0
            return ""
        m = re.search(r"<NewExternalIPAddress>(.*?)</NewExternalIPAddress>", resp)
        ext = m.group(1).strip() if m else ""
        if not ext or not _is_global_ipv4(ext):
            if ext and ext != _external_ipv4:
                _log_queue.put(
                    f"[IPv4] グローバルでないIPv4（{ext}）のため自動開放をスキップ"
                    "（CGN/MAP-E回線の可能性。WebRTC/IPv6で接続してください）")
            _external_ipv4 = ""
            _external_ipv4_port = 0
            return ""

        my_desc = f"{_UPNP_MAP_DESC}:{port}"
        # ルーターのポートマッピング表のキャッシュ（at=0.0 で無効）。
        # 個別照会が当てにならないルーターがあるので、表の全件列挙を裏取りに使う。
        tbl: dict = {"rows": None, "at": 0.0}

        def _add(ext_port: int, lease: int) -> str:
            tbl["at"] = 0.0  # 表が変わるのでキャッシュを捨てる
            return _upnp_soap(
                url, stype, "AddPortMapping",
                "<NewRemoteHost></NewRemoteHost>"
                f"<NewExternalPort>{ext_port}</NewExternalPort>"
                "<NewProtocol>TCP</NewProtocol>"
                f"<NewInternalPort>{port}</NewInternalPort>"
                f"<NewInternalClient>{internal_ip}</NewInternalClient>"
                "<NewEnabled>1</NewEnabled>"
                f"<NewPortMappingDescription>{my_desc}</NewPortMappingDescription>"
                f"<NewLeaseDuration>{lease}</NewLeaseDuration>")

        # ここに DeletePortMapping の口は置かない。この機種は削除が他の機器の登録まで
        # 巻き込んで消すので、巡回から消せる道があってはいけない。消すのは持ち主確認付きの
        # _upnp_delete_if_mine を通る2か所だけ（サーバー停止・アプリ終了と、
        # アンインストール時の掃除）。転送先が古い自分の登録は上書きAddで直る。

        def _add_perm(ext_port: int):
            """リース0（無期限）で登録し、フォルトを返す（None=成功、718=既に登録あり）。

            呼ぶのは「新しく登録する時」「ルーターがその登録は無いと明言した時」
            「起動後1回だけ期限付きを無期限へ書き換える時」の3か所だけ。同じ内容の再Addは
            ルーターの表を揺らして行を消す引き金になる（_upnp_lease_fixed の上の説明）。
            無期限の登録はサーバー停止・アプリ終了時（_upnp_close_ipv4）と
            アンインストール時（--uninstall-cleanup）に自分で消す。

            無期限を断るルーターでは期限付きで登録し、以降はその機種として延長を続ける
            （_upnp_lease_only）。IGD v1 は 0 を無期限と定めているが、v2系の機種には
            上限付きに丸めたり断ったりするものがある。"""
            global _upnp_lease_only
            if _upnp_lease_only:
                return _upnp_fault(_add(ext_port, _UPNP_FALLBACK_LEASE))
            f = _upnp_fault(_add(ext_port, 0))
            if f is None or f[0] == "718":
                return f
            lf = _upnp_fault(_add(ext_port, _UPNP_FALLBACK_LEASE))
            if lf is None or lf[0] == "718":
                _upnp_lease_only = True
                _log_queue.put(
                    f"[IPv4] UPnP: ルーターが無期限の登録を受け付けないため"
                    f"(code={f[0]} {f[1]})、{_UPNP_FALLBACK_LEASE // 60}分の期限付きで登録し、"
                    "以後は毎分延長し続けます")
                return lf
            return f  # どちらも断られた。理由は無期限の方のフォルトで報せる

        def _entry(ext_port: int):
            """個別照会の結果を（状態, 登録内容）で返す。

            'ok'     = 登録がある（内容を返す）
            'gone'   = ルーターが 714（NoSuchEntryInArray）で「その登録は無い」と
                       明言した。これは信じてよい
            'unsure' = 答えが無い／別のフォルト／中身が空の正常応答。
                       有るか無いか分からない

            714 だけを「無い」と信じる。この機種（PR-400NE系）は「その登録は無い」を
            フォルトではなく中身が空の正常応答で返すことがあり、しかも生きている登録を
            個別照会で見失うこともある。空応答を登録として読むと「転送先が空＝他人のもの」
            と判定してしまい、覚えている外部ポートを猶予なしで捨てて
            「別の機器/アプリが使用中です」まで画面に出す（実際に起きていた）。
            曖昧な答えは unsure に落とし、表の全件列挙に判断を委ねる。"""
            chk = _upnp_soap(
                url, stype, "GetSpecificPortMappingEntry",
                "<NewRemoteHost></NewRemoteHost>"
                f"<NewExternalPort>{ext_port}</NewExternalPort>"
                "<NewProtocol>TCP</NewProtocol>")
            if not chk:
                return ("unsure", None)
            f = _upnp_fault(chk)
            if f is not None:
                # 714 = NoSuchEntryInArray（その登録は無い）。それ以外は分からない。
                return ("gone", None) if f[0] == "714" else ("unsure", None)
            client = _upnp_g1(chk, "NewInternalClient")
            if not client:
                return ("unsure", None)
            return ("ok", {
                "client": client,
                "port": _upnp_g1(chk, "NewInternalPort"),
                "enabled": _upnp_g1(chk, "NewEnabled"),
                "desc": _upnp_g1(chk, "NewPortMappingDescription"),
                "lease": _upnp_g1(chk, "NewLeaseDuration"),
            })

        def _table():
            """ルーターのポートマッピング表を全件読む。読めなければ None。

            **終端まで読めなかった表は返さない（None）。** 途中で止まった表を
            「表の全部」だと思うと、まだ読んでいない位置にある自分の登録が
            「無い」ことになり、生きている転送が消滅に化ける。この区別が無いと
            後ろの方に並んでいる登録ほど誤って捨てられる（実機の表ではArcHiveの
            2行がPlexより後ろに並んでいて、実際に6回/5回消えて見えた）。
            **途中に空行が混ざった表も返さない。** 空行は終端の印にもなるし、
            読めなかった行にもなる。区別が付かないので、終端の空行（3つ続いたもの）
            以外を見たらその表には抜けがあると見なす。"""
            if tbl["rows"] is not None and time.monotonic() - float(tbl["at"]) < 20:
                return tbl["rows"]
            rows: list = []
            # 「表を終端まで読み切れたか」。行が1つ読めたかどうかではない。
            complete = False
            blanks = 0     # 連続した空行の数（この機種は終端を空行で返すことがある）
            holey = False  # 終端ではない空行＝読めなかった行の「抜け」を見たか
            for i in range(64):
                chk = _upnp_soap(url, stype, "GetGenericPortMappingEntry",
                                 f"<NewPortMappingIndex>{i}</NewPortMappingIndex>")
                if not chk:
                    # 列挙の途中でルーターが答えなくなった。ここまでの行を表の全部として
                    # 返すと、後ろに居る登録が消えたことになる。読めなかった扱いにすれば
                    # _owner() が 'unknown' を返し、何も動かない。
                    break
                if _upnp_fault(chk) is not None:
                    # 713/714 等＝表の終端。ただし直前に空行が1〜2行あった場合は、
                    # それが終端の印だったのか読めなかった行だったのか区別が付かない。
                    if blanks:
                        holey = True
                    complete = True
                    break
                if not _upnp_g1(chk, "NewExternalPort"):
                    # この機種は表の終端をフォルトではなく空の行で返すことがある。
                    # 空行を登録として数えると表が嘘になるので行には積まない。
                    # 数回続いたら終端と見なす（毎回64往復すると遅い）。
                    blanks += 1
                    if blanks >= 3:
                        complete = True
                        break
                    continue
                if blanks:
                    # 空行の後に実在の行が来た＝あの空行は終端ではなく、読めなかった行。
                    # 表の形は揃っていても抜けた位置の登録は「無い」ことになるので使わない。
                    holey = True
                blanks = 0
                rows.append({
                    "ext": _upnp_g1(chk, "NewExternalPort"),
                    "proto": _upnp_g1(chk, "NewProtocol"),
                    "client": _upnp_g1(chk, "NewInternalClient"),
                    "port": _upnp_g1(chk, "NewInternalPort"),
                    "enabled": _upnp_g1(chk, "NewEnabled"),
                    "desc": _upnp_g1(chk, "NewPortMappingDescription"),
                })
            else:
                complete = True  # 64件読み切り（この機種では起きないが表としては成立）
            tbl["rows"] = rows if (complete and not holey) else None
            tbl["at"] = time.monotonic()
            return tbl["rows"]

        def _row(ext_port: int):
            for r in _table() or []:
                if r["ext"] == str(ext_port) and r["proto"].upper() in ("TCP", ""):
                    return r
            return None

        def _classify(e: dict) -> str:
            if (e["client"] == internal_ip and e["port"] == str(port)
                    and e["enabled"] not in ("0", "false", "False")):
                return "mine"
            # 説明文が自分と完全一致かつ同じ機器宛て → 自分の古い/無効化された登録。
            # 前方一致にしないこと：同じPCで個人用(8765)と審査用(8786)が同時に動くので、
            # 製品名だけで「自分の」と判断すると相手の転送を消してしまう。
            if e["desc"] == my_desc and e["client"] == internal_ip:
                return "stale"
            return "other"

        def _owner(ext_port: int) -> str:
            """'mine'/'stale'/'other'/'free'/'unknown'（ルーターが答えなかった）。
            表が読めた時は表を正とし、714（そんな登録は無い）を信じるのは
            表が読めなかった時だけ。"""
            st, e = _entry(ext_port)
            if st == "ok" and e is not None:
                return _classify(e)
            rows = _table()  # 個別照会が答えない/見失った。表の全件列挙で裏を取る
            if rows is not None:
                r = _row(ext_port)
                return _classify(r) if r else "free"
            # 表も読めなかった。個別照会が714で「無い」と明言していたならそれは信じる
            # （信じないと、消された登録を入れ直せないまま外から繋がらなくなる）。
            return "free" if st == "gone" else "unknown"

        def _note_conflict(ext_port: int) -> None:
            global _upnp_last_conflict_note
            e = _entry(ext_port)[1] or _row(ext_port) or {}
            msg = (f"[IPv4] UPnP: 外部ポート {ext_port} は別の機器/アプリ"
                   f"（{e.get('client', '?')}:{e.get('port', '?')}"
                   f" 説明={e.get('desc', '?')}）が使用中です。奪わずに別のポートを使います")
            if msg != _upnp_last_conflict_note:
                _upnp_last_conflict_note = msg
                _log_queue.put(msg)

        def _try_open(ext_port: int):
            """外部ポートを1つ試す。戻り値: (開けたか, フォルト, 理由ラベル)。
            他人が使っているポートは奪わない（奪うと相手も奪い返して延々と取り合いになる）。"""
            who = _owner(ext_port)
            if who == "unknown":
                return (False, None, "不明")
            if who == "other":
                _upnp_abandoned.add(ext_port)
                _note_conflict(ext_port)
                return (False, None, "占有")
            if who == "mine":
                # もうこのサーバーに転送されている。無期限なので延長は要らず、
                # 同じ内容の再Addは消滅の引き金になるので何も書かない。
                if _upnp_lease_only:
                    _add_perm(ext_port)  # 無期限を受け付けないルーターだけは延長が要る
                return (True, None, "")
            # stale（説明文が完全一致で同じ機器宛ての、自分の古い登録）でも Delete はしない。
            # この機種は DeletePortMapping が他の機器の登録まで巻き込んで消す。相手が自分なので
            # 同じ外部ポートへの上書きAddは718にならず、それだけで転送先は直る。
            f = _add_perm(ext_port)
            if f and f[0] == "718":
                # 衝突と言うが登録は見えない（RemoteHost指定付きの登録やMAP-Eの許可帯外）。
                # 奪いにいかず次の候補へ。
                after = _owner(ext_port)
                if after == "mine":
                    return (True, None, "")
                return (False, None, "不明") if after == "unknown" else (False, f, "")
            elif f:
                return (False, f, "")
            # 追加が通った（フォルト無し）。これが一番確かな信号なので、照会に見えなくても
            # 開いたものとして扱う。唯一の例外は「別の機器/アプリのものになっていた」場合。
            if _owner(ext_port) == "other":
                _upnp_abandoned.add(ext_port)
                return (False, None, "占有")
            return (True, None, "")

        chosen = 0
        last_fault = None
        attempts: list = []
        occupied = False  # 候補のどれかが他人に占有されていたか（PCPフォールバックの判断に使う）
        prev = int(_config.get("upnp_external_port", 0) or 0)

        # 1) 前回成功ポートを最優先。維持の判定は冪等な再Addで行い、照会の役目は
        #    「別の機器/アプリに取られた」を見つけることだけに絞る。
        if prev and prev not in _upnp_abandoned:
            who = _owner(prev)
            if who == "other":
                occupied = True
                _upnp_abandoned.add(prev)
                _note_conflict(prev)
                attempts.append(f"{prev}=占有")
            elif who in ("mine", "unknown"):
                # ルーターが持っている（mine）、または答えなかった（unknown）。
                # どちらも何も書かない。無期限なので延長は要らず、答えが曖昧なだけで
                # 書きに行くと自分で消滅を呼び込む。
                chosen = prev
                if who == "mine":
                    _upnp_fail_streak = 0
                if _upnp_lease_only:
                    _add_perm(prev)      # 無期限を受け付けないルーターだけは延長が要る
                elif who == "mine" and not _upnp_lease_fixed:
                    # 前の版やクラッシュが残した期限付きを無期限へ（起動後1回だけ）。
                    _upnp_lease_fixed = True
                    left = (_entry(prev)[1] or {}).get("lease", "")
                    if left.isdigit() and int(left) > 0:
                        _log_queue.put_file_only(
                            f"[IPv4] UPnP: 外部ポート {prev} の登録に期限が {left} 秒"
                            "残っていたので、無期限に書き換えます（以後は延長しません）")
                        _add_perm(prev)
            else:
                # free / stale ＝ ルーターが「その登録は無い」と答えた。ここが書く場所。
                # stale でも Delete はしない（上書きAddで足りる。_try_open の説明と同じ）。
                f = _add_perm(prev)
                if f is None or f[0] == "718":
                    # 通った、または「既に登録がある」。他人のものでないことは上で確かめた。
                    chosen = prev
                    _upnp_fail_streak = 0
                else:
                    # ルーターが本当に断った。猶予のうちは今の経路を維持して様子を見る。
                    if _external_ipv4_port == prev:
                        _upnp_fail_streak += 1
                        if _upnp_fail_streak <= _UPNP_GRACE_CYCLES:
                            if _upnp_fail_streak == 1:
                                _log_queue.put(
                                    f"[IPv4] UPnP: 外部ポート {prev} の再登録を断られました"
                                    f"(code={f[0]} {f[1]})。転送は生きているものとして"
                                    f"最大{_UPNP_GRACE_CYCLES}回ぶん（約{_UPNP_GRACE_CYCLES}分）様子を見ます")
                            _external_ipv4 = ext
                            return ext
                        _log_queue.put(
                            f"[IPv4] UPnP: 外部ポート {prev} の再登録が {_upnp_fail_streak} 回続けて"
                            "断られたため、別の外部ポートを選び直します")
                    last_fault = f
                    attempts.append(f"{prev}=NG({f[0]})")

        # 2) 未確定なら候補を組み立てて順に試す
        if not chosen:
            cands: list = [port]
            if prev:
                # MAP-E向け：前回ポートと同じ残余ブロック(下位10bitの上6bit)は許可帯に入っている。
                # その中で製品/機器ごとにずらした位置を使う（全製品が同じ位置を狙うと取り合う）。
                mm, blocks = _upnp_mape_slots(internal_ip, port)
                rbase = prev % 1024 - prev % 16
                same_blk = prev - prev % 16 + mm   # 前回と同じブロックの別の位置（許可帯が確実）
                for p in [same_blk] + [b * 1024 + rbase + mm for b in blocks]:
                    if 1024 <= p <= 65535 and p != port and p != prev:
                        cands.append(p)
            # 普通のルーター用の高位フォールバック。製品/機器ごとにずらす（_upnp_host_offset）。
            base = 49152 + _upnp_host_offset(internal_ip, port)
            for off in (0, 277):
                p = base + off
                cands.append(p - 16000 if p > 65535 else p)
            seen: set = set()
            cands = [p for p in cands
                     if p and p != prev and p not in _upnp_abandoned
                     and not (p in seen or seen.add(p))]
            for ext_port in cands:
                ok, f, why = _try_open(ext_port)
                if ok:
                    chosen = ext_port
                    break
                if why == "占有":
                    occupied = True
                    attempts.append(f"{ext_port}=占有")
                elif why == "不明":
                    attempts.append(f"{ext_port}=応答なし")
                elif f:
                    last_fault = f
                    attempts.append(f"{ext_port}=NG({f[0]})")
                else:
                    attempts.append(f"{ext_port}=黙殺")

        # PCP/ポート帯スキャンは「この回線でUPnPの素直な開放が通らない」時だけの手段。
        # 一度でも開けた実績がある回線はMAP-Eではないので毎分64連打しても無意味なうえ、
        # ルーターのUPnPを疲れさせて誤判定を増やす。実績が無い時だけ、30分に1回までに絞る。
        allow_probe = ((not _upnp_ever_opened or _upnp_fail_streak >= 10)
                       and time.monotonic() >= _upnp_probe_cooldown_until)
        probed = False

        # PCP (RFC 6887): ルーターに空きポートを選ばせるので、718でも全候補占有でも有効。
        if not chosen and allow_probe and ((last_fault and last_fault[0] == "718") or occupied):
            probed = True
            gw = _pcp_gateway_ip(url)
            if gw:
                _log_queue.put_file_only(
                    f"[IPv4] PCP: ルーター {gw}:5351 へ MAP リクエスト送信中...")
                pcp_ext_ip, pcp_port = _pcp_map(gw, internal_ip, port)
                if pcp_port:
                    chosen = pcp_port
                    if _is_global_ipv4(pcp_ext_ip):
                        ext = pcp_ext_ip
                    _log_queue.put(
                        f"[IPv4] PCP: MAP-E許可帯から外部ポート {pcp_port} を自動取得しました"
                        f"（外部 {ext}:{pcp_port}）。次回は UPnP でこのポートを維持します")
                else:
                    _log_queue.put("[IPv4] PCP: 失敗（ルーターが非対応またはタイムアウト）。ポート帯スキャンを試みます")

        # MAP-E ポート帯スキャン（v6プラス系のPSIDは4bit → 先頭残余は 0,16,...,1008 の64通り）
        if not chosen and allow_probe and last_fault and last_fault[0] == "718":
            probed = True
            _log_queue.put("[IPv4] MAP-E: ポート帯スキャン開始（最大64試行）...")
            sweep_residue = None
            # 走査するブロックと下位4bitは製品/機器ごとにずらす（全製品が同じポートを狙わないように）
            mm, blocks = _upnp_mape_slots(internal_ip, port)
            for residue_start in range(0, 1024, 16):
                sweep_port = blocks[0] * 1024 + residue_start + mm
                if sweep_port in _upnp_abandoned:
                    continue
                ok, f, _why = _try_open(sweep_port)
                if ok:
                    sweep_residue = residue_start
                    chosen = sweep_port
                    _log_queue.put(
                        f"[IPv4] MAP-E: ポート帯スキャンで残余 {residue_start} を発見、"
                        f"外部ポート {sweep_port} を開放しました（外部 {ext}:{sweep_port}）")
                    break
                if f and f[0] != "718":
                    break  # 718以外のエラーはUPnP自体の問題なのでスキャン中止
            if sweep_residue is None:
                _log_queue.put("[IPv4] MAP-E: ポート帯スキャン失敗（全64残余が718）")

        if not chosen and probed:
            _upnp_probe_cooldown_until = time.monotonic() + _UPNP_PROBE_COOLDOWN
            _log_queue.put(f"[IPv4] UPnP: ポート帯の特定に失敗したため、"
                           f"{_UPNP_PROBE_COOLDOWN // 60}分間はPCP/帯スキャンを控えます"
                           "（この間も通常の開放は毎分試します）")

        if not chosen:
            note = f"[IPv4] UPnP: ポート開放の試行結果 [{', '.join(attempts)}]"
            if note != _upnp_last_fail_note:
                _upnp_last_fail_note = note
                _log_queue.put(note)
                if last_fault:
                    _log_queue.put(
                        f"[IPv4] UPnP: ポート開放を拒否されました (code={last_fault[0]} {last_fault[1]})。"
                        "MAP-E(v6プラス系)で利用可能ポート帯を特定できないか、UPnP追加不可のルーターの可能性"
                        "（IPv6/WebRTCで接続してください）")
                elif occupied:
                    _log_queue.put(
                        "[IPv4] UPnP: 候補の外部ポートがすべて他の機器/アプリに使われていました。"
                        "ルーターのポート転送設定を整理するか、設定で待ち受けポートを変えてください"
                        "（IPv6/WebRTCでは接続できます）")
                else:
                    _log_queue.put(
                        "[IPv4] UPnP: ルーターがポート開放を受理しませんでした（マッピング未登録）。"
                        "ルーターのUPnP設定をご確認ください")
            _external_ipv4 = ""
            _external_ipv4_port = 0
            return ""

        _upnp_last_conflict_note = ""  # 開けたので、次に占有されたときは再度ログを出す
        _upnp_ever_opened = True
        _upnp_fail_streak = 0
        _upnp_last_fail_note = ""

        if _config.get("upnp_external_port") != chosen:
            if prev and chosen != prev:
                _log_queue.put(f"[IPv4] UPnP: 外部ポートを {prev} から {chosen} に変更しました"
                               "（アプリ側は伝言板経由で新しいポートを受け取ります）")
                # 古い方の登録はここでは消さない。PR-400NE では DeletePortMapping が
                # 他のエントリまで巻き込んで消すことがある。無期限で登録しているので
                # 残るが、サーバー停止・アプリ終了（_upnp_close_ipv4）と
                # アンインストール時の掃除（説明文で表を走査する）で消える。ポートを
                # 替えるのは占有された時くらいになったので、残るのは高々1つ2つ。
            _config["upnp_external_port"] = chosen   # 次回最優先で試す（外部ポートの安定化）
            save_config(_config)                      # 再起動後もポートを記憶

        if (ext, chosen) != (_external_ipv4, _external_ipv4_port):
            if chosen == port:
                _log_queue.put(f"[IPv4] UPnP: TCPポート {port} を自動開放しました（外部 {ext}:{port}）")
            else:
                _log_queue.put(
                    f"[IPv4] UPnP: 外部ポート {chosen}→内部 {port} を自動開放しました（外部 {ext}:{chosen}）")
        _external_ipv4 = ext
        _external_ipv4_port = chosen
        _upnp_v4["mapped"] = (chosen, internal_ip, port, my_desc)   # 停止・終了時に消す対象
        return ext
    except Exception as e:
        msg = f"[IPv4] UPnP: 失敗 ({e})"
        if msg != _upnp_last_fail_note:
            _upnp_last_fail_note = msg
            _log_queue.put(msg)
        _upnp_v4["url"] = ""          # 次回は再探索（controlURLが変わった可能性に備える）
        _upnp_fail_streak += 1
        if _external_ipv4_port and _upnp_fail_streak <= _UPNP_GRACE_CYCLES:
            return _external_ipv4     # 一時的な異常とみなし、今の経路を維持する
        _external_ipv4 = ""
        _external_ipv4_port = 0
        return ""


def _upnp_delete_if_mine(url: str, stype: str, ext_port: int,
                         internal_ip: str, port: int, desc: str) -> bool:
    """その外部ポートの転送が自分のものなら消す。消せたら True。
    照会で「別の機器/アプリのもの」と分かったら触らない。PR-400NE は照会の答えが
    当てにならない（実在する登録を無いと言う）ので、答えが無いときは消しにいく
    （無い登録の削除はエラーが返るだけで害はない）。"""
    chk = _upnp_soap(url, stype, "GetSpecificPortMappingEntry",
                     "<NewRemoteHost></NewRemoteHost>"
                     f"<NewExternalPort>{ext_port}</NewExternalPort>"
                     "<NewProtocol>TCP</NewProtocol>")
    if chk and _upnp_fault(chk) is None:
        client = _upnp_g1(chk, "NewInternalClient")
        mine = client == internal_ip and (
            _upnp_g1(chk, "NewInternalPort") == str(port)
            or _upnp_g1(chk, "NewPortMappingDescription") == desc)
        if not mine:
            return False
    resp = _upnp_soap(url, stype, "DeletePortMapping",
                      "<NewRemoteHost></NewRemoteHost>"
                      f"<NewExternalPort>{ext_port}</NewExternalPort>"
                      "<NewProtocol>TCP</NewProtocol>")
    return bool(resp) and _upnp_fault(resp) is None


def _upnp_close_ipv4(timeout: float = 5.0) -> None:
    """このプロセスがUPnPで開けたIPv4の転送を消す（サーバー停止・アプリ終了時）。
    開けっぱなしにすると、使い終わった後もルーターに穴が残り、利用者からは見えない。
    PR-400NE は削除で他の登録を巻き込むことがあるが、それは毎分〜数分ごとに登録し直す
    他のArcHiveやPlexなら一時的で済む。穴を残し続けるほうを重く見て、終了時に1回だけ消す。"""
    if not _upnp_lock.acquire(timeout=timeout):
        _log_queue.put("[IPv4] UPnP: ポート開放の処理中だったため、転送の削除を見送りました"
                       + (f"（期限付きの登録なので最長{_UPNP_FALLBACK_LEASE // 60}分で閉じます）"
                          if _upnp_lease_only else
                          "（無期限の登録なのでルーターには残ります。"
                          "次の起動で引き継ぐか、アンインストール時に消します）"))
        return
    try:
        _upnp_release_mapping()
    finally:
        _upnp_lock.release()


def _upnp_release_mapping() -> None:
    """開けている転送を消す本体。呼ぶ側が _upnp_lock を持っていること。"""
    global _external_ipv4, _external_ipv4_port
    m = _upnp_v4.get("mapped")
    url, stype = _upnp_v4.get("url", ""), _upnp_v4.get("stype", "")
    _upnp_v4["mapped"] = None
    _external_ipv4 = ""
    _external_ipv4_port = 0
    if not m or not url:
        return
    ext_port, internal_ip, port, desc = m
    try:
        ok = _upnp_delete_if_mine(url, stype, ext_port, internal_ip, port, desc)
    except Exception:
        ok = False
    _log_queue.put(f"[IPv4] UPnP: 外部ポート {ext_port} の転送を" +
                   ("閉じました" if ok else
                    "閉じられませんでした（ルーターが応答しないか、既に閉じています）"))


def _upnp_cleanup_for_uninstall(cfg: dict) -> int:
    """アンインストール時: この設定の待受ポートで登録したArcHiveの転送をルーターから全部消す。
    以前の版が永続で登録した分や、外部ポートを切り替えたときの古い登録もここで拾う。"""
    port = int(cfg.get("port", 8765) or 8765)
    desc = f"{_UPNP_MAP_DESC}:{port}"
    ip = get_local_ip()
    url, stype = _upnp_discover_wan_ipv4()
    if not url:
        return 0
    targets: set = set()
    prev = int(cfg.get("upnp_external_port", 0) or 0)
    if prev:
        targets.add(prev)
    for i in range(64):   # 先に全件読む（消しながら読むと番号がずれる）
        chk = _upnp_soap(url, stype, "GetGenericPortMappingEntry",
                         f"<NewPortMappingIndex>{i}</NewPortMappingIndex>")
        if not chk or _upnp_fault(chk) is not None:
            break
        ext = _upnp_g1(chk, "NewExternalPort")
        if (_upnp_g1(chk, "NewPortMappingDescription") == desc
                and _upnp_g1(chk, "NewInternalClient") == ip and ext.isdigit()):
            targets.add(int(ext))
    return sum(1 for p in sorted(targets)
               if _upnp_delete_if_mine(url, stype, p, ip, port, desc))


def _ipv6_monitor_thread() -> None:
    """サーバーのグローバルIPv6/IPv4アドレスを60秒ごとに監視する。
    変化時にFirebaseへ登録し、UPnPでルーターのIPv6 FW（ピンホール）と
    IPv4ポート（PPPoE等でグローバルIPv4がある回線）を自動開放する。
    IPv4ポートマッピングは毎ループ呼び出しでリースを更新する。
    Firebase未設定 / IPv6・IPv4なし環境では該当処理をスキップ（LAN動作に影響なし）。"""
    global _ipv6_monitor_running
    fb = _fb_cfg()
    if not fb:
        _ipv6_monitor_running = False
        return
    room_id = _config.get("room_id", "")
    if not room_id:
        _ipv6_monitor_running = False
        return
    port = int(_config.get("port", 8765))

    token = _firebase_anon_signin(fb["api_key"])
    if not token:
        _log_queue.put("[IPv6] Firebase認証失敗: IPv6監視を無効化")
        _ipv6_monitor_running = False
        return
    auth: dict = {"api_key": fb["api_key"], "token": token}

    last_ipv6 = ""
    last_ipv4 = ""
    last_ipv4_port = 0
    while _ipv6_monitor_running:
        changed = False
        ipv6 = get_global_ipv6()
        if not _config.get("report_ipv6", True) or _support_state.get("blocked"):
            # 設定でOFFにされた／安全装置が働いた場合は即座に空へ倒す（通常の
            # 一時的な取得失敗と違い「静かに保持」せず確実にFirebaseへ反映する）。
            if last_ipv6:
                last_ipv6 = ""
                changed = True
        elif ipv6 and ipv6 != last_ipv6:
            _upnp_open_ipv6(ipv6, port)       # IPv6 FWはアドレス変化時に開く
            last_ipv6 = ipv6
            changed = True

        # IPv4は毎ループ呼び出し＝ポートマッピングのリース更新も兼ねる（設定OFF/非対応なら""）。
        # 停止・終了の後始末（_upnp_close_ipv4）とすれ違って開け直さないよう、ロックの中で
        # 停止フラグを見てから開ける。
        with _upnp_lock:
            if not _ipv6_monitor_running:
                break
            ext_v4 = _upnp_open_ipv4(get_local_ip(), port)
        if (ext_v4, _external_ipv4_port) != (last_ipv4, last_ipv4_port):
            last_ipv4 = ext_v4
            last_ipv4_port = _external_ipv4_port
            changed = True

        if changed:
            try:
                _fb_put_retry(
                    fb["database_url"],
                    f"rooms/{room_id}/host",
                    {"ipv6": last_ipv6, "ipv4": last_ipv4,
                     "ipv4_port": last_ipv4_port, "ts": int(time.time())},
                    auth,
                )
                _log_queue.put(
                    f"[接続情報] Firebase更新: IPv6={last_ipv6 or 'なし'} / "
                    f"IPv4={(f'{last_ipv4}:{last_ipv4_port}' if last_ipv4 else 'なし')}")
            except Exception as e:
                _log_queue.put(f"[接続情報] Firebase更新エラー: {e}")
        # 60秒待機（1秒刻みで終了フラグをチェックするので即座に止まれる）
        for _ in range(60):
            if not _ipv6_monitor_running:
                break
            time.sleep(1)


# ─── 新しい版の通知 ─────────────────────────────────────────────────────────────
# 外からの接続を受けるソフトは、古い部品（Python/OpenSSL/uvicorn）のまま動き続けるのが
# 一番危ない。自動で入れ替えまではしないが、新しい版が出たことは必ず目に入るようにする。
_UPDATE_API  = "https://api.github.com/repos/tozionsdoor/ComicServer/releases/latest"
_UPDATE_PAGE = "https://github.com/tozionsdoor/ComicServer/releases/latest"
_update_started: bool = False
_update_latest: str = ""          # 見つかった新しい版（例 "v1.2.3"）。無ければ空


def _version_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


_UPDATE_ASSET = "ArcHive_Setup.exe"
# インストーラーを取りに行ってよい場所（GitHubのリリース配布元だけ。転送先も含めて確かめる）
_UPDATE_HOSTS = {"github.com", "objects.githubusercontent.com",
                 "release-assets.githubusercontent.com"}
_UPDATE_MAX_BYTES = 400 * 1024 * 1024


def _fetch_latest_release_info() -> dict:
    """GitHubの最新リリースを調べる。{"tag", "url", "size", "sha256"}（無い項目は空/0）。
    取れなければ例外。送るのは問い合わせだけ。"""
    req = urllib.request.Request(_UPDATE_API, headers={
        "User-Agent": f"ArcHiveServer/{APP_VERSION}",
        "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read(2 * 1024 * 1024).decode("utf-8", "replace"))
    return _parse_release_info(data)


def _parse_release_info(data) -> dict:
    info = {"tag": "", "url": "", "size": 0, "sha256": ""}
    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return info
    info["tag"] = str(data.get("tag_name") or "")[:50]
    for a in data.get("assets") or []:
        if not isinstance(a, dict) or a.get("name") != _UPDATE_ASSET:
            continue
        url = str(a.get("browser_download_url") or "")
        if not _update_url_ok(url):
            break
        info["url"] = url
        try:
            info["size"] = max(0, int(a.get("size") or 0))
        except (TypeError, ValueError):
            info["size"] = 0
        dg = str(a.get("digest") or "")
        if re.fullmatch(r"sha256:[0-9a-fA-F]{64}", dg):
            info["sha256"] = dg[7:].lower()
        break
    return info


def _fetch_latest_release() -> str:
    """GitHubの最新リリースのタグを返す。取れなければ空。"""
    return _fetch_latest_release_info()["tag"]


def _update_url_ok(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return u.scheme == "https" and (u.hostname or "").lower() in _UPDATE_HOSTS


class _UpdateRedirect(urllib.request.HTTPRedirectHandler):
    """転送先もGitHubの配布元（https）に限る。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _update_url_ok(newurl):
            raise urllib.error.URLError(f"想定外の転送先です: {urllib.parse.urlsplit(newurl).hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_update(info: dict, dest: Path, progress=None, cancel=None) -> None:
    """インストーラーを dest に保存する。サイズとSHA-256（GitHubが公開している値）を確かめ、
    合わなければ消して例外。progress(済み, 全体) を時々呼ぶ。cancel() が真なら中止。"""
    url = info.get("url") or ""
    if not _update_url_ok(url):
        raise ValueError("ダウンロード先がGitHubではありません")
    size = int(info.get("size") or 0)
    if size > _UPDATE_MAX_BYTES:
        raise ValueError("ファイルが大きすぎます")
    opener = urllib.request.build_opener(_UpdateRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": f"ArcHiveServer/{APP_VERSION}"})
    h = hashlib.sha256()
    got = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    try:
        with opener.open(req, timeout=30) as r, open(tmp, "wb") as f:
            if not _update_url_ok(r.geturl()):
                raise ValueError("想定外の転送先です")
            total = size or int(r.headers.get("Content-Length") or 0)
            while True:
                if cancel and cancel():
                    raise InterruptedError("中止しました")
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > _UPDATE_MAX_BYTES or (size and got > size):
                    raise ValueError("ファイルの大きさが公開されている値と違います")
                h.update(chunk)
                f.write(chunk)
                if progress:
                    progress(got, total)
        if size and got != size:
            raise ValueError("ダウンロードが途中で切れました")
        want = info.get("sha256") or ""
        if want and h.hexdigest() != want:
            raise ValueError("ファイルの中身が公開されているもの（SHA-256）と一致しません")
        if dest.exists():
            dest.unlink()
        tmp.replace(dest)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


# ─── 安全装置（更新が止まったときに外部公開を自動で止める） ─────────────────────────
# 開発が止まったり、利用者が更新しなかったりすると、古い部品（OpenSSL等）の穴を抱えたまま
# インターネットに公開され続ける。そこで次のどちらかになったら、外部からの直接接続
# （UPnPのポート開放・IPv6/IPv4直結の広告・LAN外からのHTTP）を自動で止める。
#   1) support.json の min_safe_version より古い版（開発者が「この版は危ない」と宣言した）
#   2) サポート期限切れ: 期限 = max(APP_BUILD_DATE + 365日, support.json の supported_until)
#      開発者が新しい版を出すか supported_until を延ばし続ける限り止まらない（生存確認）。
# 止めてもLAN内とWebRTC経由（ポートを開けず、部屋IDを知らないと届かない）は使える。
# support.json は GitHub に置き、取れなければ前回の内容で判断する（消されても期限で止まる）。
_SUPPORT_URL = "https://raw.githubusercontent.com/tozionsdoor/ComicServer/master/support.json"
_SUPPORT_GRACE_DAYS = 365
_SUPPORT_WARN_DAYS = 30


def _parse_date(v):
    try:
        return datetime.date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


def _fetch_support_manifest() -> dict | None:
    """GitHub の support.json を読む。取れなければ例外。知っている項目だけ取り出す。"""
    req = urllib.request.Request(_SUPPORT_URL, headers={
        "User-Agent": f"ArcHiveServer/{APP_VERSION}", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read(64 * 1024).decode("utf-8", "replace"))
    if not isinstance(data, dict):
        return None
    return {k: data[k][:300] for k in ("min_safe_version", "supported_until", "message")
            if isinstance(data.get(k), str)}


def _evaluate_support(manifest, today=None) -> dict:
    """この版で外部公開を続けてよいかを判断する（ネット不要。manifest は前回取れた内容）。"""
    today = today or datetime.date.today()
    m = manifest if isinstance(manifest, dict) else {}
    msg = str(m.get("message") or "")
    minv = str(m.get("min_safe_version") or "")
    if minv and _version_tuple(minv) and _version_tuple(APP_VERSION) < _version_tuple(minv):
        return {"blocked": True, "days_left": 0, "deadline": "", "message": msg,
                "reason": f"この版（v{APP_VERSION}）には安全上の問題が見つかっています"}
    built = _parse_date(APP_BUILD_DATE) or today
    deadline = built + datetime.timedelta(days=_SUPPORT_GRACE_DAYS)
    su = _parse_date(m.get("supported_until"))
    if su and su > deadline:
        deadline = su
    left = (deadline - today).days
    if left < 0:
        return {"blocked": True, "days_left": left, "deadline": deadline.isoformat(), "message": msg,
                "reason": f"この版（v{APP_VERSION}）のサポート期限（{deadline.isoformat()}）を過ぎました"}
    return {"blocked": False, "days_left": left, "deadline": deadline.isoformat(), "message": msg,
            "reason": ""}


def support_check_now(today=None) -> tuple:
    """保存済みの support.json と今日の日付で判断し、状態を更新する。(状態, 変わったか) を返す。"""
    st = _evaluate_support(_config.get("support_manifest"), today)
    before = dict(_support_state)
    _support_state.update(st)
    changed = (before.get("blocked"), before.get("days_left")) != (st["blocked"], st["days_left"])
    if changed:
        extra = f"（{st['message']}）" if st["message"] else ""
        if st["blocked"]:
            if not before.get("blocked"):
                _log_queue.put(f"[安全] {st['reason']}。外部からの直接接続（ポート開放・IPv6/IPv4直結）を"
                               f"止めました。LAN内とWebRTC経由は使えます。新しい版に更新してください{extra}: "
                               f"{_UPDATE_PAGE}")
        elif before.get("blocked"):
            _log_queue.put("[安全] サポート期間内に戻ったため、外部からの直接接続を再開します"
                           "（IPv6直結はサーバーの再起動後に戻ります）")
        elif st["days_left"] is not None and st["days_left"] <= _SUPPORT_WARN_DAYS:
            _log_queue.put(f"[安全] あと{st['days_left']}日（{st['deadline']}）で、この版の外部からの"
                           f"直接接続を止めます。新しい版に更新してください{extra}: {_UPDATE_PAGE}")
    return dict(_support_state), changed


def support_notice_due(st: dict) -> bool:
    """画面・トレイで知らせるべき状態か（止めている／期限が近い）。"""
    return bool(st.get("blocked")) or (st.get("days_left") is not None
                                       and st["days_left"] <= _SUPPORT_WARN_DAYS)


def start_update_check(on_found, on_support=None) -> None:
    """起動1分後と以後1日1回: support.json と最新リリースを確かめ（設定 update_check がOFFなら
    ネットには出ない）、安全装置の判断をし直す。新しい版は on_found(tag)、安全装置の
    状態の変化や期限の接近は on_support(状態) で知らせる。"""
    global _update_started
    if _update_started:
        return
    _update_started = True

    def _loop():
        global _update_latest
        time.sleep(60)
        while True:
            if _config.get("update_check", True):
                try:
                    m = _fetch_support_manifest()
                    if m is not None and m != _config.get("support_manifest"):
                        _config["support_manifest"] = m
                        save_config(_config)
                except Exception:
                    pass   # オフライン・GitHub障害等。前回の内容で判断する
                try:
                    tag = _fetch_latest_release()
                    if tag and _version_tuple(tag) > _version_tuple(APP_VERSION) and tag != _update_latest:
                        _update_latest = tag
                        _log_queue.put(f"[更新] 新しい版 {tag} が公開されています（今は v{APP_VERSION}）。"
                                       f"安全のため更新してください: {_UPDATE_PAGE}")
                        on_found(tag)
                except Exception:
                    pass   # オフライン等。次の日にまた確かめる
            try:
                st, changed = support_check_now()
                if on_support and (changed or support_notice_due(st)):
                    on_support(st)
            except Exception:
                pass
            time.sleep(24 * 3600)
    threading.Thread(target=_loop, daemon=True).start()


def start_ipv6_monitor() -> None:
    """IPv6監視スレッドを起動（多重起動防止）。"""
    global _ipv6_monitor_running
    if _ipv6_monitor_running:
        return
    _ipv6_monitor_running = True
    threading.Thread(target=_ipv6_monitor_thread, daemon=True).start()


# ─── Uvicorn スレッド ──────────────────────────────────────────────────────────
class _NoSignalServer(uvicorn.Server):
    """スレッド内で動かすため、シグナルハンドラ登録をスキップする"""
    def install_signal_handlers(self) -> None:
        pass

class _UvicornThread(threading.Thread):
    def __init__(self, host: str, port: int,
                 ssl_certfile: str = "", ssl_keyfile: str = ""):
        super().__init__(daemon=True)
        # timeout_keep_alive: uvicorn の既定は5秒。一方 Dart(dart:io) の
        # HttpClient は使い終わった接続を既定15秒プールに残し、しかも取り出した
        # 接続がサーバー側で閉じられていても張り直してくれない（GETの再送もしない）。
        # 差の10秒間に来た最初のリクエストは必ず
        # 「Connection closed before full header was received」で即死するため、
        # 書棚を眺めてから本を開いた時の1ページ目がブロークンアイコンになっていた。
        # クライアントの保持時間より長くして、切るのは常にクライアント側にする。
        # server_header=False: 全応答の「server: uvicorn」を出さない（走査サイトの目印になる）
        kw: dict = dict(host=host, port=port, log_config=None,
                        timeout_keep_alive=75, server_header=False)
        if ssl_certfile and ssl_keyfile:
            kw["ssl_certfile"] = ssl_certfile
            kw["ssl_keyfile"]  = ssl_keyfile
        self._srv = _NoSignalServer(uvicorn.Config(api, **kw))
        self._sock: socket.socket | None = None
        # host="::" で IPv4/IPv6 を1本のソケットで受けたいが、Windowsの既定では
        # IPv6ソケットが V6ONLY=1（IPv6のみ）になりIPv4を取りこぼす（uvicorn任せだと
        # これが起きる）。自前でソケットを作り V6ONLY=0（デュアルスタック）を明示設定し
        # uvicornに渡すことで、1本でIPv4(::ffff:a.b.c.d形式)とIPv6を同時に受ける。
        if host in ("::", "::0"):
            try:
                sk = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                sk.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sk.bind(("::", port))
                sk.listen(2048)
                self._sock = sk
            except OSError as e:
                # デュアルスタック不可の環境では uvicorn 任せ（IPv6のみ）にフォールバック
                _log_queue.put(f"[WARN] デュアルスタック設定失敗、IPv6のみで継続: {e}")
                self._sock = None
        self.error: str = ""

    def run(self) -> None:
        import traceback
        try:
            if self._sock is not None:
                asyncio.run(self._srv.serve(sockets=[self._sock]))
            else:
                asyncio.run(self._srv.serve())
        except Exception as e:
            tb = traceback.format_exc()
            self.error = str(e)
            _log_queue.put(f"[ERROR] サーバー起動失敗: {e}")
            _log_queue.put(f"[ERROR] {tb}")

    def stop(self) -> None:
        self._srv.should_exit = True

_server_thread:    _UvicornThread | None = None

# uvicorn のログを _log_queue に流す
class _QueueHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "uvicorn.access":
            msg = record.getMessage()
            if '" 200' in msg or '" 304' in msg or 'favicon.ico' in msg:
                return  # 正常アクセス・faviconは表示しない
        # リクエスト1本1本の行（アクセスログの404/403など）と uvicorn 自身の起動
        # メッセージは画面には出さない。外から覗かれた404が数本流れるだけで、本当に
        # 見たい行が押し出される。後から追うのには要るのでファイルには残す。
        # 警告以上は画面に出す（ASGIの例外=500は uvicorn.error が ERROR で渡して
        # くるので、落ちた時は従来どおり画面に出る）。
        if record.levelno >= logging.WARNING:
            _log_queue.put(f"[{record.levelname}] {record.getMessage()}")
        else:
            _log_queue.put_file_only(f"[{record.levelname}] {record.getMessage()}")

_q_handler = _QueueHandler()
_q_handler.setLevel(logging.INFO)
# 親の "uvicorn" だけにハンドラを付ける。子は propagate で親に流れるので重複しない
_uv_root = logging.getLogger("uvicorn")
_uv_root.addHandler(_q_handler)
_uv_root.setLevel(logging.INFO)
# 子ロガーは親に任せる（propagate=True はデフォルトなので設定不要）
for _n in ("uvicorn.access", "uvicorn.error"):
    logging.getLogger(_n).setLevel(logging.INFO)

# ─── カラーパレット ────────────────────────────────────────────────────────────
BG       = "#1e1e2e"
PANEL    = "#181825"
FG       = "#cdd6f4"
FG_DIM   = "#a6adc8"
FG_GREEN = "#a6e3a1"
FG_RED   = "#f38ba8"
ACCENT   = "#89b4fa"

# ウィンドウ操作の選択肢。設定ファイルの値 → 画面に出す日本語。
MINIMIZE_LABELS = {"minimize": "タスクバーに最小化", "tray": "システムトレイに格納"}
CLOSE_LABELS    = {"exit":     "サーバーの終了",     "tray": "システムトレイに格納"}

# ─── ヘルプHTML（help.htmlが見つからない場合のフォールバック） ────────────────────
HELP_HTML = (Path(__file__).parent / "help.html").read_text(encoding="utf-8") if (Path(__file__).parent / "help.html").exists() else ""

# ─── GUI アプリ ────────────────────────────────────────────────────────────────
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MangaServer")
        self.geometry("760x600")
        self.minsize(640, 500)
        self.configure(bg=BG)
        try:
            self.iconbitmap(str(ICON_PATH))
        except Exception:
            pass
        self._tray = None
        self._handling_minimize = False
        self.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.bind("<Unmap>", self._on_unmap)

        global _config
        _config = load_config()

        self._build()
        self._update_dir_list()
        self._update_device_list()
        self._log(f"MangaServer v{APP_VERSION} 起動 | Python {sys.version.split()[0]}")
        self._update_tag = ""
        st, _ = support_check_now()   # 前回の support.json と今日の日付で、起動前に判断しておく
        self._refresh_notice(notify=support_notice_due(st))
        start_update_check(lambda tag: self.after(0, lambda: self._show_update(tag)),
                           lambda st: self.after(0, lambda: self._refresh_notice(notify=True)))
        if not UNRAR_AVAILABLE:
            self._log(f"[警告] WinRAR が見つかりません（RAR/CBR は使用不可）: {UNRAR_PATH}")
        self.after(2000, self._poll_devices)

        resume = _config.pop("resume_server_after_update", None)
        if resume is not None:
            save_config(_config)
        if (isinstance(resume, (int, float)) and 0 <= time.time() - resume < 3600
                and not (os.environ.get("ARCHIVE_AUTOSTART") == "1" or AUTOSTART_ARG in sys.argv[1:])):
            # 「更新を確認」からインストールして起動し直した: 動いていたサーバーを再開する
            self._log(f"[更新] v{APP_VERSION} に更新しました。サーバーを再開します")
            self.after(500, self._start_server)

        if os.environ.get("ARCHIVE_AUTOSTART") == "1" or AUTOSTART_ARG in sys.argv[1:]:
            # 無人運用インスタンス(ARCHIVE_AUTOSTART=1)、または Windows起動時の
            # スタートアップ登録経由(--autostart引数)での起動:
            # 起動後に自動でサーバー起動→トレイに格納
            self.after(500, self._start_server)
            self.after(1500, self._hide_to_tray)

    # ── UI 構築 ────────────────────────────────────────────────────────────────
    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)
        self._build_header()
        self._build_main()
        self._build_log()
        self._build_toolbar()
        self.after(100, self._poll_log)

    def _build_header(self):
        f = tk.Frame(self, bg=PANEL, pady=8)
        f.grid(row=0, column=0, sticky="ew")
        f.columnconfigure(3, weight=1)

        tk.Label(f, text="MangaServer", bg=PANEL, fg=FG,
                 font=("Yu Gothic UI", 13, "bold")).grid(row=0, column=0, padx=(14, 4))

        # いまの版（パッと見で分かるように、タイトルのすぐ横）
        tk.Label(f, text=f"v{APP_VERSION}", bg=PANEL, fg=FG_DIM,
                 font=("Yu Gothic UI", 9)).grid(row=0, column=1, padx=(0, 12), sticky="s", pady=(0, 3))

        self._dot = tk.Label(f, text="●", bg=PANEL, fg=FG_RED, font=("", 16))
        self._dot.grid(row=0, column=2, padx=(0, 4))

        self._status_lbl = tk.Label(f, text="停止中", bg=PANEL, fg=FG_DIM,
                                     font=("Yu Gothic UI", 10))
        self._status_lbl.grid(row=0, column=3, sticky="w")

        # 新しい版がある／安全装置が働いた・期限が近いときだけ出す（_refresh_notice）
        # クリックで「更新を確認」と同じ流れ（ダウンロード→インストール画面）
        self._update_lbl = tk.Label(f, text="", bg="#f9e2af", fg=PANEL,
                                    font=("Yu Gothic UI", 9, "bold"), cursor="hand2")
        self._update_lbl.bind("<Button-1>", lambda e: self._check_update_manual())

        self._update_btn = tk.Button(f, text="更新を確認", bg="#2a2a4a", fg=FG, relief="flat",
                                     font=("Yu Gothic UI", 9), padx=8, cursor="hand2",
                                     command=self._check_update_manual)
        self._update_btn.grid(row=0, column=5, padx=(8, 0), sticky="e")

        help_lbl = tk.Label(f, text=" ？ ", bg=ACCENT, fg=PANEL,
                            font=("Yu Gothic UI", 10, "bold"), cursor="hand2")
        help_lbl.grid(row=0, column=6, padx=14, sticky="e")
        help_lbl.bind("<Button-1>", lambda e: self._open_help())

    def _build_main(self):
        main = tk.Frame(self, bg=BG)
        main.grid(row=1, column=0, sticky="ew", padx=10, pady=(10, 0))
        main.columnconfigure(0, weight=3)
        main.columnconfigure(1, weight=2)
        main.rowconfigure(1, weight=1)

        # 左: スキャンフォルダ
        lf = tk.LabelFrame(main, text=" 本棚登録 ", bg=BG, fg=FG,
                            font=("Yu Gothic UI", 9), pady=4)
        lf.grid(row=0, column=0, rowspan=2, sticky="nsew", padx=(0, 8))
        lf.columnconfigure(0, weight=1)
        lf.rowconfigure(0, weight=1)

        self._dir_lb = tk.Listbox(
            lf, bg=PANEL, fg=FG, selectbackground=ACCENT,
            selectforeground=BG, font=("Consolas", 9),
            height=8, borderwidth=0, highlightthickness=0)
        self._dir_lb.grid(row=0, column=0, columnspan=2, sticky="ew", padx=6, pady=2)

        btn_f = tk.Frame(lf, bg=BG)
        btn_f.grid(row=1, column=0, columnspan=2, sticky="w", padx=4)
        tk.Button(btn_f, text="＋ 追加", bg="#2a2a4a", fg=FG, relief="flat",
                  font=("Yu Gothic UI", 9), padx=8,
                  command=self._add_dir).pack(side=tk.LEFT, padx=2)
        tk.Button(btn_f, text="－ 削除", bg="#2a2a4a", fg=FG, relief="flat",
                  font=("Yu Gothic UI", 9), padx=8,
                  command=self._remove_dir).pack(side=tk.LEFT, padx=2)

        self._books_lbl = tk.Label(lf, text="登録: 0 冊", bg=BG, fg=FG_DIM,
                                    font=("Yu Gothic UI", 8))
        self._books_lbl.grid(row=2, column=0, columnspan=2, sticky="w", padx=6, pady=2)

        # 右: 設定
        rf = tk.LabelFrame(main, text=" 接続設定 ", bg=BG, fg=FG,
                           font=("Yu Gothic UI", 9), pady=4)
        rf.grid(row=0, column=1, sticky="nsew")
        rf.columnconfigure(1, weight=1)

        # ポート番号
        tk.Label(rf, text="ポート番号", bg=BG, fg=FG_DIM,
                 font=("Yu Gothic UI", 9)).grid(row=0, column=0, padx=8, pady=5, sticky="w")
        self._port_entry = tk.Entry(rf, bg=PANEL, fg=FG, insertbackground=FG,
                                    relief="flat", font=("Consolas", 10))
        self._port_entry.insert(0, str(_config.get("port", 8765)))
        self._port_entry.grid(row=0, column=1, padx=(0, 8), pady=5, sticky="ew")

        tk.Button(rf, text="保存", bg="#2a2a4a", fg=FG, relief="flat",
                  font=("Yu Gothic UI", 9), padx=10, command=self._save_settings
                  ).grid(row=0, column=2, padx=(0, 8), pady=5)
        tk.Label(rf, text="変更するとサーバーの再起動が必要です", bg=BG, fg=FG_DIM,
                 font=("Yu Gothic UI", 8)).grid(row=1, column=0, columnspan=3,
                                                padx=8, pady=(0, 4), sticky="w")

        # 右下: 端末
        # 別窓だと「スマホでペアリング → 窓を開いて承認」の往復が要るので常設にした。
        # _config はサーバースレッドと同じ辞書なので、承認待ちはここに自動で出てくる。
        self._dev_frame = tk.LabelFrame(main, text=" 端末 ", bg=BG, fg=FG,
                                        font=("Yu Gothic UI", 9), pady=4)
        self._dev_frame.grid(row=1, column=1, sticky="nsew", pady=(8, 0))
        self._dev_frame.columnconfigure(0, weight=1)
        self._dev_frame.rowconfigure(0, weight=1)

        self._dev_lb = tk.Listbox(
            self._dev_frame, bg=PANEL, fg=FG, selectbackground=ACCENT, selectforeground=BG,
            font=("Consolas", 9), height=5, borderwidth=0, highlightthickness=0)
        self._dev_lb.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=2)
        dev_sb = ttk.Scrollbar(self._dev_frame, command=self._dev_lb.yview)
        dev_sb.grid(row=0, column=1, sticky="ns", padx=(0, 6), pady=2)
        self._dev_lb.configure(yscrollcommand=dev_sb.set)
        self._device_ids: list[str] = []
        self._device_sig = None

        btn_df = tk.Frame(self._dev_frame, bg=BG)
        btn_df.grid(row=1, column=0, columnspan=2, sticky="w", padx=4, pady=(2, 0))
        tk.Button(btn_df, text="✓ 承認", bg="#1a472a", fg=FG_GREEN, relief="flat",
                  font=("Yu Gothic UI", 9), padx=8, command=self._approve_device
                  ).pack(side=tk.LEFT, padx=2)
        tk.Button(btn_df, text="失効", bg="#3a2a0a", fg="#f9e2af", relief="flat",
                  font=("Yu Gothic UI", 9), padx=8, command=self._revoke_device
                  ).pack(side=tk.LEFT, padx=2)
        tk.Button(btn_df, text="✕ 削除", bg="#3a0a0a", fg=FG_RED, relief="flat",
                  font=("Yu Gothic UI", 9), padx=8, command=self._remove_device
                  ).pack(side=tk.LEFT, padx=2)

    def _build_log(self):
        f = tk.Frame(self, bg=BG)
        f.grid(row=2, column=0, sticky="nsew", padx=10, pady=6)
        f.rowconfigure(0, weight=1)
        f.columnconfigure(0, weight=1)

        self._log_box = tk.Text(
            f, bg="#0d0d1a", fg="#d4d4d4",
            font=("Consolas", 8), state=tk.DISABLED,
            borderwidth=0, highlightthickness=0, height=10)
        vsb = ttk.Scrollbar(f, command=self._log_box.yview)
        self._log_box.configure(yscrollcommand=vsb.set)
        self._log_box.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")

    def _build_toolbar(self):
        f = tk.Frame(self, bg=BG)
        f.grid(row=3, column=0, pady=8)

        self._start_btn = tk.Button(
            f, text="▶  サーバー起動", width=16,
            bg="#1a472a", fg=FG_GREEN, activebackground="#155724",
            font=("Yu Gothic UI", 10, "bold"), relief="flat", pady=6,
            command=self._start_server)
        self._start_btn.pack(side=tk.LEFT, padx=8)

        self._stop_btn = tk.Button(
            f, text="■  停止", width=10,
            bg="#3a0a0a", fg=FG_RED, activebackground="#2d0808",
            font=("Yu Gothic UI", 10), relief="flat", pady=6,
            state=tk.DISABLED, command=self._stop_server)
        self._stop_btn.pack(side=tk.LEFT, padx=4)

        tk.Button(
            f, text="再スキャン", width=10,
            bg="#2a2a4a", fg=FG, relief="flat",
            font=("Yu Gothic UI", 10), pady=6,
            command=self._do_scan).pack(side=tk.LEFT, padx=8)

        self._browser_btn = tk.Button(
            f, text="🌐 ブラウザで開く", width=15,
            bg="#2a2a4a", fg=ACCENT, relief="flat",
            font=("Yu Gothic UI", 10), pady=6,
            state=tk.DISABLED, command=self._open_browser)
        self._browser_btn.pack(side=tk.LEFT, padx=4)

        tk.Button(
            f, text="⚙ 詳細設定", width=12,
            bg="#1a2a3a", fg=ACCENT, relief="flat",
            font=("Yu Gothic UI", 10), pady=6,
            command=self._open_advanced_settings).pack(side=tk.LEFT, padx=(8, 0))


    # ── フォルダ操作 ───────────────────────────────────────────────────────────
    def _add_dir(self):
        d = filedialog.askdirectory(title="スキャンするフォルダを選択")
        if d and d not in _config["scan_dirs"]:
            _config["scan_dirs"].append(d)
            save_config(_config)
            self._update_dir_list()
            self._log(f"フォルダ追加: {d}")
            # 稼働中サーバーの本棚(_books)へ即反映（再起動不要）
            threading.Thread(target=self._scan_bg, daemon=True).start()

    def _remove_dir(self):
        sel = self._dir_lb.curselection()
        if not sel:
            return
        d = _config["scan_dirs"][sel[0]]
        _config["scan_dirs"].pop(sel[0])
        save_config(_config)
        self._update_dir_list()
        self._log(f"フォルダ削除: {d}")
        # 稼働中サーバーの本棚(_books)へ即反映（再起動不要）
        threading.Thread(target=self._scan_bg, daemon=True).start()

    def _update_dir_list(self):
        self._dir_lb.delete(0, tk.END)
        for d in _config.get("scan_dirs", []):
            self._dir_lb.insert(tk.END, d)

    # ── 端末 ───────────────────────────────────────────────────────────────────
    # 表示幅を揃えるため、状態はどれも全角4文字にしてある。
    DEVICE_STATUS = {
        "pending":  ("承認待ち", "#f9e2af"),
        "approved": ("承認済み", FG),
        "revoked":  ("失効済み", FG_DIM),
    }

    @staticmethod
    def _device_signature():
        """一覧を作り直す必要があるかの判定用。ペアリングで_configが書き換わると変化する。"""
        return [(did, d.get("status"), d.get("name"))
                for did, d in sorted((_config.get("devices") or {}).items())]

    def _update_device_list(self):
        keep = None
        sel = self._dev_lb.curselection()
        if sel and sel[0] < len(self._device_ids):
            keep = self._device_ids[sel[0]]

        self._dev_lb.delete(0, tk.END)
        self._device_ids.clear()
        pending = 0
        for did, d in (_config.get("devices") or {}).items():
            if did == "browser-local":
                continue
            status = d.get("status", "pending")
            label, color = self.DEVICE_STATUS.get(status, (status, FG_DIM))
            if status == "pending":
                pending += 1
            ts = (d.get("approved_at") or d.get("requested_at") or "")[:10]
            self._device_ids.append(did)
            self._dev_lb.insert(tk.END, f"{label}  {d.get('name', '不明')}  ({did[:8]})  {ts}")
            self._dev_lb.itemconfigure(tk.END, foreground=color)

        if keep in self._device_ids:
            i = self._device_ids.index(keep)
            self._dev_lb.selection_set(i)
            self._dev_lb.see(i)

        if not self._device_ids:
            self._dev_lb.insert(
                tk.END, "  （端末はまだありません。アプリの「LAN内を探す」で出ます）")
            self._dev_lb.itemconfigure(tk.END, foreground=FG_DIM)

        # 承認待ちは見出しに出す。ログを見ていなくても気づけるように。
        self._dev_frame.configure(
            text=f" 端末（承認待ち {pending} 台） " if pending else " 端末 ",
            fg="#f9e2af" if pending else FG)
        self._device_sig = self._device_signature()

    def _poll_devices(self):
        """サーバースレッドと同じ_config辞書を見ているので、ペアリングはここで拾える。
        毎回作り直すと選択が飛ぶため、変化したときだけ更新する。"""
        try:
            if self._device_signature() != self._device_sig:
                self._update_device_list()
        except tk.TclError:
            return
        self.after(2000, self._poll_devices)

    def _selected_device(self):
        sel = self._dev_lb.curselection()
        if not sel or sel[0] >= len(self._device_ids):
            return None, None
        did = self._device_ids[sel[0]]
        return did, _config.get("devices", {}).get(did)

    def _approve_device(self):
        did, d = self._selected_device()
        if not d:
            return
        if d.get("status") == "approved":
            return
        d["token"]       = _new_token()
        d["status"]      = "approved"
        d["approved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        save_config(_config)
        self._log(f"[認証] 端末を承認しました: {d.get('name', did[:8])}")
        self._update_device_list()

    def _revoke_device(self):
        """接続だけ止める。登録は残るので、あとから「承認」で戻せる
        （reg_tokenを残しておけばアプリ側のポーリングがそのまま復帰する）。"""
        did, d = self._selected_device()
        if not d or d.get("status") == "revoked":
            return
        d["status"] = "revoked"
        d["token"]  = ""
        save_config(_config)
        self._log(f"[認証] 端末を失効させました: {d.get('name', did[:8])}")
        self._update_device_list()

    def _remove_device(self):
        did, d = self._selected_device()
        if not d:
            return
        name = d.get("name", did[:8])
        if not messagebox.askyesno(
                "端末を削除",
                f"「{name}」の登録を削除しますか？\n"
                "再び使うにはアプリからのペアリングをやり直しになります。"):
            return
        _config.get("devices", {}).pop(did, None)
        save_config(_config)
        self._log(f"[認証] 端末を削除しました: {name}")
        self._update_device_list()

    # ── Windows起動時の自動起動 ────────────────────────────────────────────────
    def _open_startup_folder(self):
        """登録先のスタートアップフォルダをExplorerで開く（実体を目で確認できるように）。"""
        try:
            autostart_open_folder()
        except Exception as e:
            messagebox.showerror("自動起動", f"フォルダを開けませんでした:\n{e}")

    # ── 詳細設定 ───────────────────────────────────────────────────────────────
    def _open_advanced_settings(self):
        """メイン画面に出していない設定をまとめて編集する。
        上から順に「普通の人が一度は決める項目」→「既定のままで動く技術寄りの項目」の並び。"""
        win = tk.Toplevel(self, bg=BG)
        win.title("詳細設定")
        win.geometry("640x640")
        win.configure(bg=BG)
        win.transient(self)

        # 保存/キャンセルは先に下端へ確保しておく。あとから pack すると、
        # 上のセクションが伸びたときにボタンが窓の外へ押し出されてしまうため。
        btn_f = tk.Frame(win, bg=BG)
        btn_f.pack(side=tk.BOTTOM, pady=14)

        # Database URLが長いなど、内容が窓に収まらないことがあるので本文はスクロールさせる。
        canvas = tk.Canvas(win, bg=BG, highlightthickness=0)
        vsb = ttk.Scrollbar(win, command=canvas.yview)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        canvas.configure(yscrollcommand=vsb.set)
        body = tk.Frame(canvas, bg=BG)
        body_id = canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(body_id, width=e.width))
        # ホイールはToplevelに束ねる。bindtags経由で子ウィジェット上でも拾えるので、
        # bind_all(アプリ全体を巻き込む)を使わずにこのダイアログ内だけで効く。
        win.bind("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))

        entries: dict[str, tk.Entry] = {}

        def section(title):
            lf = tk.LabelFrame(body, text=f" {title} ", bg=BG, fg=FG,
                               font=("Yu Gothic UI", 9), pady=4)
            lf.pack(fill=tk.X, padx=10, pady=(8, 0))
            lf.columnconfigure(1, weight=1)
            return lf

        def row(parent, r, key, label, value, hint="", secret=False):
            tk.Label(parent, text=label, bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 9)
                     ).grid(row=r, column=0, padx=(8, 6), pady=3, sticky="w")
            e = tk.Entry(parent, bg=PANEL, fg=FG, insertbackground=FG, relief="flat",
                         font=("Consolas", 9), show="*" if secret else "")
            e.insert(0, value)
            e.grid(row=r, column=1, padx=(0, 8), pady=3, sticky="ew")
            entries[key] = e
            if hint:
                tk.Label(parent, text=hint, bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 8)
                         ).grid(row=r + 1, column=1, padx=(0, 6), sticky="w")
            return e

        # ── 起動とウィンドウ操作 ──────────────────────────────────────────────
        # 毎日は触らないが最初に一度は必ず決める項目なので、技術寄りの項目より上に置く。
        sw = section("起動とウィンドウ操作")

        def _om(parent, var, options):
            m = tk.OptionMenu(parent, var, *options)
            m.config(bg=PANEL, fg=FG, activebackground=ACCENT, activeforeground=BG,
                     relief="flat", font=("Yu Gothic UI", 9), anchor="w",
                     highlightthickness=0, bd=0)
            m["menu"].config(bg=PANEL, fg=FG, activebackground=ACCENT,
                             activeforeground=BG, font=("Yu Gothic UI", 9))
            return m

        tk.Label(sw, text="最小化ボタン", bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 9)
                 ).grid(row=0, column=0, padx=(8, 6), pady=3, sticky="w")
        min_var = tk.StringVar(value=MINIMIZE_LABELS.get(
            _config.get("on_minimize", "minimize"), "タスクバーに最小化"))
        _om(sw, min_var, list(MINIMIZE_LABELS.values())).grid(
            row=0, column=1, columnspan=2, padx=(0, 8), pady=3, sticky="w")

        tk.Label(sw, text="閉じるボタン", bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 9)
                 ).grid(row=1, column=0, padx=(8, 6), pady=3, sticky="w")
        close_var = tk.StringVar(value=CLOSE_LABELS.get(
            _config.get("on_close", "exit"), "サーバーの終了"))
        _om(sw, close_var, list(CLOSE_LABELS.values())).grid(
            row=1, column=1, columnspan=2, padx=(0, 8), pady=3, sticky="w")

        # 自動起動はレジストリ(Runキー)ではなくスタートアップフォルダの
        # ショートカットで登録する（理由は autostart_* 群の冒頭コメント）。
        as_ok, as_reason = autostart_is_supported()
        as_var = tk.BooleanVar(value=as_ok and autostart_is_enabled())
        as_cb = tk.Checkbutton(
            sw, text="Windows起動時に自動で開始してトレイに常駐する",
            variable=as_var, bg=BG, fg=FG_DIM, selectcolor=PANEL,
            activebackground=BG, activeforeground=FG, font=("Yu Gothic UI", 9))
        as_cb.grid(row=2, column=0, columnspan=2, padx=(6, 0), pady=(6, 0), sticky="w")
        if as_ok:
            tk.Button(sw, text="登録先フォルダを開く", bg="#2a2a4a", fg=FG, relief="flat",
                      font=("Yu Gothic UI", 8), padx=6, command=self._open_startup_folder
                      ).grid(row=2, column=2, padx=(0, 8), pady=(6, 0), sticky="e")
            as_note = ("スタートアップフォルダにショートカットを1つ置くだけです"
                       "（レジストリは使いません）。インストーラーがレジストリに登録した"
                       "古い自動起動が残っていた場合は、ここで保存すると一緒に片付きます。")
        else:
            as_cb.configure(state=tk.DISABLED)
            as_note = as_reason
        tk.Label(sw, text=as_note, bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 8),
                 justify="left", wraplength=560
                 ).grid(row=3, column=0, columnspan=3, padx=(28, 6), pady=(0, 4), sticky="w")

        tk.Label(body, text="ここから下は通常は変更不要です。"
                            "外出先からうまくつながらないときに使います。",
                 bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 8), justify="left",
                 wraplength=580).pack(anchor="w", padx=12, pady=(14, 0))

        s2 = section("接続")
        upnp_var = tk.BooleanVar(value=bool(_config.get("upnp_ipv4_open", True)))
        tk.Checkbutton(s2, text="UPnPでIPv4ポートを自動開放（外出先から直接閲覧）",
                       variable=upnp_var, bg=BG, fg=FG_DIM, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG,
                       font=("Yu Gothic UI", 9)
                       ).grid(row=0, column=0, columnspan=3, padx=6, pady=3, sticky="w")
        tk.Label(s2, text="ルーターに穴を開けてIPv4でも外から直接つながるようにします",
                 bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 8)
                 ).grid(row=1, column=0, columnspan=3, padx=(28, 6), sticky="w")
        ipv6_var = tk.BooleanVar(value=bool(_config.get("report_ipv6", True)))
        tk.Checkbutton(s2, text="IPv6アドレスを端末に知らせる（IPv6直結を使う）",
                       variable=ipv6_var, bg=BG, fg=FG_DIM, selectcolor=PANEL,
                       activebackground=BG, activeforeground=FG,
                       font=("Yu Gothic UI", 9)
                       ).grid(row=2, column=0, columnspan=3, padx=6, pady=3, sticky="w")
        tk.Label(s2, text="切ると外からの接続はIPv4(UPnP)経由かP2Pフォールバックだけになります",
                 bg=BG, fg=FG_DIM, font=("Yu Gothic UI", 8)
                 ).grid(row=3, column=0, columnspan=3, padx=(28, 6), sticky="w")

        s3 = section("Firebase（P2Pのシグナリング）")
        fb = _config.get("firebase") or {}
        row(s3, 0, "fb_api_key", "APIキー", fb.get("api_key", ""),
            hint="両方とも空欄 = 開発者共通の既定プロジェクトを使います")
        row(s3, 2, "fb_database_url", "Database URL", fb.get("database_url", ""))

        s4 = section("WebRTC（直結できないときのP2Pフォールバック）")
        row(s4, 0, "stun", "STUNサーバー", ", ".join(_config.get("stun_servers") or []),
            hint="カンマ区切り。空欄 = stun:stun.l.google.com:19302")
        turn = _config.get("turn") or {}
        row(s4, 2, "turn_url", "TURN URL", turn.get("url", ""),
            hint="TURNは任意。設定するとNATが厳しい環境でも中継でつながります")
        row(s4, 4, "turn_user", "TURN ユーザー名", turn.get("username", ""))
        row(s4, 5, "turn_cred", "TURN パスワード", turn.get("credential", ""), secret=True)

        def save():
            try:
                self._apply_advanced_settings(
                    on_minimize=min_var.get(),
                    on_close=close_var.get(),
                    autostart_enabled=bool(as_var.get()) if as_ok else None,
                    upnp_ipv4_open=bool(upnp_var.get()),
                    report_ipv6=bool(ipv6_var.get()),
                    fb_api_key=entries["fb_api_key"].get(),
                    fb_database_url=entries["fb_database_url"].get(),
                    stun_text=entries["stun"].get(),
                    turn_url=entries["turn_url"].get(),
                    turn_username=entries["turn_user"].get(),
                    turn_credential=entries["turn_cred"].get(),
                )
            except Exception as e:
                # 自動起動の登録/解除に失敗したとき。ダイアログは閉じずに残して、
                # チェックを外してもう一度保存できるようにする。
                messagebox.showerror("詳細設定", f"保存できませんでした: {e}")
                return
            self._log("詳細設定を保存しました"
                      "（IPv4/IPv6の変更は60秒以内、STUN/TURNはサーバー再起動後に反映）")
            win.destroy()

        tk.Button(btn_f, text="保存", bg="#1a472a", fg=FG_GREEN, relief="flat",
                  font=("Yu Gothic UI", 9), padx=20, command=save).pack(side=tk.LEFT, padx=4)
        tk.Button(btn_f, text="キャンセル", bg="#2a2a4a", fg=FG, relief="flat",
                  font=("Yu Gothic UI", 9), padx=20, command=win.destroy).pack(side=tk.LEFT, padx=4)

    def _apply_advanced_settings(self, *, on_minimize: str, on_close: str,
                                 autostart_enabled: bool | None, upnp_ipv4_open: bool,
                                 report_ipv6: bool, fb_api_key: str, fb_database_url: str,
                                 stun_text: str, turn_url: str, turn_username: str,
                                 turn_credential: str) -> None:
        """詳細設定の入力値を設定に反映して保存する。
        「空欄 = 既定を使う」の解釈をここに集約してあるので、UIと切り離して検証できる。
        autostart_enabled が None のときは自動起動に対応していない環境なので触らない。"""
        # 自動起動だけは設定ファイルではなく実ファイル(ショートカット)の操作なので
        # 失敗しうる。先に済ませて、失敗したら何も保存せずに例外を呼び出し元へ返す。
        # 正しい状態は「.lnkがあり、旧Runキー(インストーラーが作った値)は無い」。
        # is_enabled同士で比べると、旧Runキーだけ残った状態で「有効」に見えてしまい、
        # チェックONのまま保存してもショートカットが作られないまま素通りしてしまう。
        if autostart_enabled is not None and (
                autostart_enabled != _autostart_shortcut_exists()
                or _autostart_legacy_run_exists()):
            if autostart_enabled:
                lnk, legacy = autostart_enable()
                self._log(f"Windows起動時の自動起動を有効にしました: {lnk}")
                self._log(f"  起動されるコマンド: {autostart_describe()}")
            else:
                legacy = autostart_disable()
                self._log("Windows起動時の自動起動を解除しました（ショートカットを削除）")
            if legacy:
                self._log("  インストーラーが登録した古い自動起動（レジストリ）も削除しました")

        _config["on_minimize"] = {v: k for k, v in MINIMIZE_LABELS.items()}[on_minimize]
        _config["on_close"] = {v: k for k, v in CLOSE_LABELS.items()}[on_close]
        _config["upnp_ipv4_open"] = bool(upnp_ipv4_open)
        _config["report_ipv6"] = bool(report_ipv6)

        # 空欄のキーは書き出さない。シグナリング側がDEFAULT_FIREBASEへ
        # フォールバックする作りなので、設定ファイルを見たときに
        # 「既定を使っている」と一目で分かるようにするため。
        fb_new = {}
        if fb_api_key.strip():
            fb_new["api_key"] = fb_api_key.strip()
        if fb_database_url.strip():
            fb_new["database_url"] = fb_database_url.strip()
        _config["firebase"] = fb_new

        stun = [v.strip() for v in stun_text.replace("\n", ",").split(",") if v.strip()]
        _config["stun_servers"] = stun or list(DEFAULT_CONFIG["stun_servers"])

        _config["turn"] = {
            "url":        turn_url.strip(),
            "username":   turn_username.strip(),
            "credential": turn_credential.strip(),
        } if turn_url.strip() else {}

        save_config(_config)

    # ── 設定保存 ───────────────────────────────────────────────────────────────
    def _save_settings(self):
        try:
            _config["port"] = int(self._port_entry.get().strip())
        except ValueError:
            messagebox.showerror("エラー", "ポート番号は整数で入力してください")
            return
        save_config(_config)
        self._log("ポート番号を保存しました（サーバー再起動後に反映）")

    # ── スキャン ───────────────────────────────────────────────────────────────
    def _do_scan(self):
        if not _config.get("scan_dirs"):
            messagebox.showwarning("警告", "スキャンするフォルダを追加してください")
            return
        threading.Thread(target=self._scan_bg, daemon=True).start()

    def _scan_bg(self):
        self._log("スキャン開始...")
        n = scan_books(_config.get("scan_dirs", []))
        self._log(f"スキャン完了: {n} 冊登録")
        self.after(0, lambda: self._books_lbl.configure(text=f"登録: {n} 冊"))

    # ── ポート確認 ─────────────────────────────────────────────────────────────
    @staticmethod
    def _port_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("", port))
                return True
            except OSError:
                return False

    # ── サーバー起動/停止 ──────────────────────────────────────────────────────
    def _start_server(self):
        if not _config.get("scan_dirs"):
            if not messagebox.askyesno(
                    "確認", "本棚フォルダが未設定です。\nこのまま起動しますか？"):
                return

        port = _config.get("port", 8765)
        if not self._port_available(port):
            messagebox.showerror("エラー",
                f"ポート {port} は既に使用中です。\n"
                "前回のサーバーが完全に停止していないか、\n"
                "別のアプリが使用しています。\n\n"
                "しばらく待つか、ポート番号を変更してください。")
            return

        # UIを即更新してからバックグラウンドで起動処理（スキャンがあるのでメインスレッドをブロックしない）
        self._start_btn.configure(state=tk.DISABLED)
        self._stop_btn.configure(state=tk.NORMAL)
        self._dot.configure(fg="#f9e2af")
        self._status_lbl.configure(text="準備中...", fg="#f9e2af")
        threading.Thread(target=self._start_server_bg, daemon=True).start()

    def _start_server_bg(self):
        import traceback
        global _server_thread
        try:
            if not _books:
                self._log("スキャン中（初回）...")
                n = scan_books(_config.get("scan_dirs", []))
                self._log(f"スキャン完了: {n} 冊")
                self.after(0, lambda: self._books_lbl.configure(text=f"登録: {n} 冊"))
            else:
                n = len(_books)
                self._log(f"スキャン済み: {n} 冊")

            self._log_detail("[DEBUG] TLS証明書確認中...")
            fp = ensure_tls_cert()
            self._log_detail(f"  cert fingerprint: {fp[:16]}…")

            self._log_detail("[DEBUG] UvicornThread 作成中...")
            host = _config.get("host", "0.0.0.0")
            port = _config.get("port", 8765)
            cert = str(CERT_PATH)
            key  = str(KEY_PATH)
            # "0.0.0.0"(IPv4全アドレス)は"::"(デュアルスタック)に昇格し、1本のソケットで
            # IPv4/IPv6を同時に受ける。以前はIPv4とIPv6を別スレッドで2本立てていたが、
            # uvicornのIPv6ソケットはIPv4空間も掴む(V6ONLY=0)ため、同じポートでIPv4側と
            # 衝突しWindowsで10048エラーになっていた。1本に統合してこれを解消する。
            listen_host = "::" if host in ("0.0.0.0", "") else host
            if _support_state.get("blocked") and listen_host in ("::", "::0"):
                # 安全装置が働いている間はIPv6で待ち受けない（IPv6はルーター次第で外から
                # 直接届く）。LAN内のアプリはIPv4で繋ぐので影響しない。
                listen_host = "0.0.0.0"
                self._log("[安全] 外部からの直接接続を止めているため、IPv4（LAN）だけで待ち受けます")
            _server_thread = _UvicornThread(listen_host, port, cert, key)
            self._log_detail("[DEBUG] start() 呼び出し...")
            _server_thread.start()
            self._log_detail("[DEBUG] start() 完了")

            start_discovery_responder()   # LAN自動発見の応答を開始
            start_webrtc_signaling()      # WebRTC P2Pシグナリングを開始（Firebase未設定なら即終了）
            start_ipv6_monitor()          # IPv6監視 + Firebase登録 + UPnP自動開放

            self._log_detail("[DEBUG] IPアドレス取得中...")
            ip  = get_local_ip()
            url = f"https://{ip}:{port}"
            self.after(0, lambda: self._status_lbl.configure(
                text=f"起動中...  {url}", fg="#f9e2af"))
            self._log(f"サーバー起動中: {url}（HTTPS）")
            self._log(f"  登録冊数: {n} 冊")
            self.after(5000, lambda: self._check_server_alive(url))

        except Exception as e:
            tb = traceback.format_exc()
            self._log(f"[ERROR] 起動処理でエラー: {e}")
            self._log(f"[ERROR] {tb}")
            self.after(0, lambda: self._dot.configure(fg=FG_RED))
            self.after(0, lambda: self._status_lbl.configure(text="起動失敗", fg=FG_RED))
            self.after(0, lambda: self._start_btn.configure(state=tk.NORMAL))
            self.after(0, lambda: self._stop_btn.configure(state=tk.DISABLED))
            self.after(0, lambda: messagebox.showerror(
                "起動エラー", f"サーバーの起動に失敗しました。\n\n{e}"))

    def _check_server_alive(self, url: str):
        """起動5秒後にスレッドが生きているか確認。成功後にキャッシュ生成を開始する。"""
        if _server_thread and _server_thread.is_alive():
            self._dot.configure(fg=FG_GREEN)
            self._status_lbl.configure(text=f"稼働中  {url}", fg=FG_GREEN)
            self._browser_btn.configure(state=tk.NORMAL)
            self._log("サーバー起動完了")
            # サーバー起動確認後にキャッシュ生成を開始
            if _books and not _preloading:
                self._log("バックグラウンドでサムネイルキャッシュを生成します...")
                start_preload()
        else:
            err = (_server_thread.error if _server_thread and _server_thread.error
                   else "不明なエラー（ログを確認してください）")
            self._dot.configure(fg=FG_RED)
            self._status_lbl.configure(text="起動失敗", fg=FG_RED)
            self._start_btn.configure(state=tk.NORMAL)
            self._stop_btn.configure(state=tk.DISABLED)
            self._log(f"[ERROR] サーバーが起動できませんでした: {err}")
            messagebox.showerror("サーバー起動失敗",
                f"サーバーを起動できませんでした。\n\n{err}")

    def _stop_server(self):
        global _server_thread, _ipv6_monitor_running
        if _server_thread:
            _server_thread.stop()
            _server_thread = None
        _ipv6_monitor_running = False   # IPv6監視スレッドを停止
        threading.Thread(target=_upnp_close_ipv4, daemon=True).start()   # ルーターの転送も閉じる
        self._dot.configure(fg=FG_RED)
        self._status_lbl.configure(text="停止中", fg=FG_DIM)
        self._start_btn.configure(state=tk.NORMAL)
        self._stop_btn.configure(state=tk.DISABLED)
        self._browser_btn.configure(state=tk.DISABLED)
        self._log("サーバーを停止しました")

    def _open_browser(self):
        """既定ブラウザで内蔵ビューワーを開く（?token= でCookie認証を通す）。"""
        if not (_server_thread and _server_thread.is_alive()):
            messagebox.showinfo("ブラウザで開く", "先にサーバーを起動してください。")
            return
        port  = _config.get("port", 8765)
        token = _browser_token()
        webbrowser.open(f"https://127.0.0.1:{port}/?token={token}")
        self._log_detail("ブラウザでビューワーを開きました")

    # ── 閉じる / 最小化 / システムトレイ ──────────────────────────────────────
    def _make_tray_image(self):
        """トレイ用アイコンを読み込む（無ければ本のシルエットを生成）。"""
        try:
            return Image.open(TRAY_ICON_PATH).convert("RGBA").resize((64, 64), Image.LANCZOS)
        except Exception:
            img = Image.new("RGB", (64, 64), (24, 24, 37))
            d = ImageDraw.Draw(img)
            d.rectangle([16, 10, 50, 54], fill=(137, 180, 250))   # 表紙
            d.rectangle([16, 10, 26, 54], fill=(203, 166, 247))   # 背表紙
            d.rectangle([30, 20, 46, 23], fill=(24, 24, 37))      # 帯
            return img

    def _on_close_window(self):
        if _config.get("on_close", "exit") == "tray":
            self._hide_to_tray()
        else:
            self._quit_app()

    def _minimize_action(self):
        if _config.get("on_minimize", "minimize") == "tray":
            self._hide_to_tray()
        else:
            self.iconify()

    def _on_unmap(self, event):
        if event.widget is not self or self._handling_minimize:
            return
        self._handling_minimize = True
        self.after(0, self._check_minimized)

    def _check_minimized(self):
        try:
            if self.state() != "iconic":
                return
            self.withdraw()
            self._minimize_action()
        finally:
            self._handling_minimize = False

    def _hide_to_tray(self):
        """ウィンドウを隠してシステムトレイに常駐させる。"""
        if not _TRAY_AVAILABLE:
            messagebox.showinfo(
                "システムトレイ",
                "トレイ常駐に必要な pystray が見つからないため、最小化します。")
            self.iconify(); return
        self.withdraw()
        if self._tray is None:
            menu = pystray.Menu(
                pystray.MenuItem("表示", lambda *_: self.after(0, self._show_window),
                                 default=True),
                pystray.MenuItem("終了", lambda *_: self.after(0, self._quit_app)),
            )
            self._tray = pystray.Icon("MangaServer", self._make_tray_image(),
                                      "MangaServer", menu)
            threading.Thread(target=self._tray.run, daemon=True).start()
        self._log_detail("システムトレイに格納しました（トレイアイコンから復帰）")

    def _show_update(self, tag: str) -> None:
        """新しい版があることをヘッダーとトレイ通知で知らせる。"""
        self._update_tag = tag
        self._refresh_notice(notify=False)
        self._tray_notify(f"新しい版 {tag} が公開されています。安全のため更新してください。")

    def _refresh_notice(self, notify: bool = False) -> None:
        """ヘッダーのお知らせを出し直す。安全装置 > 期限が近い > 新しい版 の順に優先。"""
        st = _support_state
        days = st.get("days_left")
        if st.get("blocked"):
            text, bg = " 外部からの直接接続を止めています。更新してください（クリックで開く） ", "#f38ba8"
            tray = (f"{st.get('reason')}。外部からの直接接続を止めました（LAN内とWebRTCは使えます）。"
                    "新しい版に更新してください。")
        elif days is not None and days <= _SUPPORT_WARN_DAYS:
            text, bg = f" あと{days}日で外部からの直接接続を止めます。更新してください ", "#f9e2af"
            tray = f"あと{days}日で、この版の外部からの直接接続を止めます。新しい版に更新してください。"
        elif self._update_tag:
            text, bg = f" 新しい版 {self._update_tag} があります（クリックで更新） ", "#f9e2af"
            tray = ""
        else:
            self._update_lbl.grid_remove()
            return
        self._update_lbl.configure(text=text, bg=bg)
        self._update_lbl.grid(row=0, column=4, padx=(8, 0), sticky="e")
        if notify and tray:
            self._tray_notify(tray)

    def _check_update_manual(self) -> None:
        """「更新を確認」: 最新リリースを調べ、新しければダウンロードしてインストール画面を開く。
        設定 update_check がOFFでも、押したときだけは確かめる。"""
        if getattr(self, "_update_busy", False):
            return
        self._update_busy = True
        self._update_btn.configure(state=tk.DISABLED, text="確認中…")

        def _work():
            try:
                info = _fetch_latest_release_info()
                err = ""
            except Exception as e:
                info, err = None, str(e)[:200]
            self.after(0, lambda: self._on_update_checked(info, err))
        threading.Thread(target=_work, daemon=True).start()

    def _update_idle(self) -> None:
        self._update_busy = False
        try:
            self._update_btn.configure(state=tk.NORMAL, text="更新を確認")
        except Exception:
            pass

    def _on_update_checked(self, info, err: str) -> None:
        global _update_latest
        tag = (info or {}).get("tag", "")
        if not tag:
            self._update_idle()
            if messagebox.askyesno(
                    "更新を確認",
                    "新しい版を確認できませんでした。\n"
                    + (f"（{err}）\n" if err else "")
                    + "\n配布ページをブラウザで開きますか？", parent=self):
                webbrowser.open(_UPDATE_PAGE)
            return
        if _version_tuple(tag) <= _version_tuple(APP_VERSION):
            _update_latest = ""          # 最新だった: アプリにも知らせない
            self._update_idle()
            messagebox.showinfo("更新を確認", f"お使いの v{APP_VERSION} が最新です。", parent=self)
            return
        self._update_tag = tag
        _update_latest = tag             # 手で確認した時も端末が /api/status で気付けるように
        self._refresh_notice(notify=False)
        if not info.get("url"):
            self._update_idle()
            if messagebox.askyesno(
                    "更新を確認",
                    f"新しい版 {tag} があります（今は v{APP_VERSION}）。\n"
                    "インストーラーが見つからなかったため、配布ページを開きますか？", parent=self):
                webbrowser.open(_UPDATE_PAGE)
            return
        mb = f"約{info['size'] / 1024 / 1024:.0f}MB" if info.get("size") else ""
        if not messagebox.askyesno(
                "更新を確認",
                f"新しい版 {tag} があります（今は v{APP_VERSION}）。\n\n"
                f"インストーラー（{mb}）をダウンロードして、インストール画面を開きますか？\n"
                "開いたあと、このアプリはいったん終了します（サーバーも止まります）。\n"
                "インストールが終わると起動し直し、動いていたサーバーは再開します。", parent=self):
            self._update_idle()
            return
        self._download_and_install(info)

    def _download_and_install(self, info: dict) -> None:
        dlg = tk.Toplevel(self)
        dlg.title("更新をダウンロード中")
        dlg.configure(bg=BG)
        dlg.resizable(False, False)
        dlg.transient(self)
        lbl = tk.Label(dlg, text=f"{info['tag']} をダウンロードしています…", bg=BG, fg=FG,
                       font=("Yu Gothic UI", 10))
        lbl.pack(padx=20, pady=(16, 8))
        bar = ttk.Progressbar(dlg, length=320, mode="determinate", maximum=1000)
        bar.pack(padx=20)
        state = {"cancel": False, "last": 0.0}

        def _cancel():
            state["cancel"] = True
        tk.Button(dlg, text="キャンセル", bg="#2a2a4a", fg=FG, relief="flat",
                  font=("Yu Gothic UI", 9), padx=8, command=_cancel).pack(pady=12)
        dlg.protocol("WM_DELETE_WINDOW", _cancel)

        def _progress(got, total):
            now = time.monotonic()
            if now - state["last"] < 0.15 and got != total:
                return
            state["last"] = now

            def _ui():
                with contextlib.suppress(Exception):
                    if total:
                        bar.configure(value=got * 1000 // total)
                        lbl.configure(text=f"{info['tag']} をダウンロードしています… "
                                           f"{got / 1048576:.1f} / {total / 1048576:.1f} MB")
                    else:
                        lbl.configure(text=f"{info['tag']} をダウンロードしています… "
                                           f"{got / 1048576:.1f} MB")
            self.after(0, _ui)

        dest = Path(os.environ.get("TEMP") or Path.home()) / "ArcHiveUpdate" / _UPDATE_ASSET

        def _work():
            try:
                _download_update(info, dest, _progress, lambda: state["cancel"])
                err = ""
            except InterruptedError:
                err = "cancel"
            except Exception as e:
                err = str(e)[:200] or type(e).__name__
            self.after(0, lambda: _done(err))

        def _done(err):
            with contextlib.suppress(Exception):
                dlg.destroy()
            if err:
                self._update_idle()
                if err != "cancel" and messagebox.askyesno(
                        "更新", f"ダウンロードできませんでした。\n（{err}）\n\n"
                        "配布ページをブラウザで開きますか？", parent=self):
                    webbrowser.open(_UPDATE_PAGE)
                return
            self._launch_installer(dest)

        threading.Thread(target=_work, daemon=True).start()

    def _launch_installer(self, path: Path) -> None:
        """インストーラーを普通に（画面ありで）起動し、このアプリは終了する。
        インストーラーの最後の「ArcHive Server を起動する」で新しい版が立ち上がる。"""
        try:
            subprocess.Popen([str(path)], close_fds=True,
                             creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        except Exception as e:
            self._update_idle()
            messagebox.showerror("更新", f"インストーラーを起動できませんでした。\n{e}\n\n"
                                 f"保存先: {path}", parent=self)
            return
        self._log(f"[更新] インストーラーを起動しました（{path}）。アプリを終了します")
        if _server_thread:
            # 起動し直したらサーバーを再開する（1時間以内のみ）
            _config["resume_server_after_update"] = time.time()
            with contextlib.suppress(Exception):
                save_config(_config)
        self.after(300, self._quit_app)

    def _tray_notify(self, msg: str) -> None:
        if self._tray is not None:
            try:
                self._tray.notify(msg, "ArcHive Server")
            except Exception:
                pass

    def _open_help(self):
        help_src = _app_dir() / "help.html"
        if help_src.exists():
            webbrowser.open(help_src.as_uri())
            return
        if HELP_HTML:
            import tempfile
            tmp = Path(tempfile.gettempdir()) / "archive_help.html"
            tmp.write_text(HELP_HTML, encoding="utf-8")
            webbrowser.open(tmp.as_uri())

    def _show_window(self):
        """トレイからウィンドウを復帰させる。"""
        if self._tray is not None:
            self._tray.stop(); self._tray = None
        self.deiconify(); self.lift(); self.focus_force()

    def _quit_app(self):
        """トレイとサーバーを片付けてアプリを終了する。"""
        global _ipc_sock
        if _ipc_sock:
            try: _ipc_sock.close()
            except Exception: pass
            _ipc_sock = None
        if self._tray is not None:
            try: self._tray.stop()
            except Exception: pass
            self._tray = None
        # Firebase の presence ノードを削除してから終了（蓄積防止）
        global _server_thread, _signaling_running, _ipv6_monitor_running
        _signaling_running = False
        _ipv6_monitor_running = False
        # ルーターに開けた転送を閉じる（presence削除と並行。最大約5秒）
        upnp_t = threading.Thread(target=_upnp_close_ipv4, daemon=True)
        upnp_t.start()
        if _signaling_auth:
            def _delete_presence():
                try:
                    fb = _fb_cfg()
                    if fb:
                        db_url = fb["database_url"].rstrip("/")
                        room_id = _config.get("room_id", "")
                        _fb_delete(db_url, f"rooms/{room_id}/presence",
                                   _signaling_auth["token"])
                except Exception:
                    pass
            t = threading.Thread(target=_delete_presence, daemon=True)
            t.start()
            t.join(timeout=3)   # 最大3秒待って終了
        upnp_t.join(timeout=6)
        if _server_thread:
            try: _server_thread.stop()
            except Exception: pass
            _server_thread = None
        self.destroy()

    # ── ログ ───────────────────────────────────────────────────────────────────
    def _log(self, msg: str) -> None:
        _log_queue.put(msg)

    def _log_detail(self, msg: str) -> None:
        """ログファイルにだけ書く（画面のログ欄には出さない）。
        起動のたびに流れる経過や、見れば分かる報告はこちらへ。"""
        _log_queue.put_file_only(msg)

    def _poll_log(self) -> None:
        msgs: list[str] = []
        try:
            while True:
                msgs.append(_log_queue.get_nowait())
        except queue.Empty:
            pass
        if msgs:
            self._log_box.configure(state=tk.NORMAL)
            self._log_box.insert(tk.END, "\n".join(msgs) + "\n")
            # Textは末尾に必ず改行を1つ持つので、行数は末尾の位置より1少ない
            over = int(self._log_box.index("end-1c").split(".")[0]) - 1 - LOG_BOX_LINES
            if over > 0:
                self._log_box.delete("1.0", f"{over + 1}.0")
            self._log_box.see(tk.END)
            self._log_box.configure(state=tk.DISABLED)
        self.after(100, self._poll_log)


# ─── フォルダの移動防止 ───────────────────────────────────────────────────────
# Windowsは実行中のexeを含むフォルダでも、同じドライブ内でのリネーム(=移動)なら
# 許してしまう（実測で確認済み。プロセスは動いたまま、移動元だけが消える）。
# 移動されても _app_dir() は起動時に決めた値のままなので、
#   - 設定(manga_server_config.json)の保存が、親フォルダごと消えていて失敗する
#   - 自動起動の.lnkも証明書も、消えたはずの古い場所を指したままになる
# という「画面上は動いているのに設定が保存されない」状態になる。一番気づきにくい
# 壊れ方なので、そもそも移動させないほうがいい。
#
# 仕組み: 共有指定なしで開かれたファイルが中にひとつでもあると、Windowsは親フォルダの
# リネームを拒否する。Pythonの素の open() がまさにそれ（読み取り共有は許すので、
# バックアップソフトのコピーは妨げない）。起動中だけロックファイルを開いておけば、
# Explorerが「フォルダーまたはファイルが別のプログラムで開かれています」という
# 見慣れたメッセージで止めてくれる。
FOLDER_LOCK_PATH = _app_dir() / ".folder_lock"

# 開いたファイルオブジェクトはここで保持する。GCされて閉じるとロックの意味が無くなる。
_folder_lock_handle = None

_FOLDER_LOCK_NOTICE = (
    "ArcHive Serverの起動中だけ開かれるファイルです。\n"
    "開いている間はこのフォルダを移動・削除できません。\n"
    "（起動中に移動されると設定の保存先を見失うのを防ぐため）\n"
    "サーバーを終了すると自動で消えます。手で消しても問題ありません。\n"
)


def _acquire_folder_lock() -> bool:
    """ロックを取る。取れたらTrue。
    書き込めない場所に置かれている等で失敗しても、起動そのものは止めない。"""
    global _folder_lock_handle
    if _folder_lock_handle is not None:
        return True
    try:
        try:
            # 既存があれば "w" で作り直さず開き直す。隠し属性が付いたファイルに対して
            # "w"(=CREATE_ALWAYS)はWindowsに拒否されるため（SambaのNASなどでは、
            # ドットで始まるファイルを隠しファイル扱いにする設定が珍しくない）。
            f = open(FOLDER_LOCK_PATH, "r+", encoding="utf-8")
            f.truncate(0)
        except FileNotFoundError:
            f = open(FOLDER_LOCK_PATH, "w", encoding="utf-8")
        f.write(_FOLDER_LOCK_NOTICE)
        f.flush()
    except OSError:
        return False
    _folder_lock_handle = f
    atexit.register(_release_folder_lock)
    return True


def _release_folder_lock() -> None:
    """ロックを外してファイルも消す。
    強制終了された場合は残るが、次回起動時に開き直すだけなので実害はない。"""
    global _folder_lock_handle
    if _folder_lock_handle is None:
        return
    f, _folder_lock_handle = _folder_lock_handle, None
    try:
        f.close()
    except OSError:
        pass
    try:
        FOLDER_LOCK_PATH.unlink(missing_ok=True)
    except OSError:
        pass


# ─── 単一インスタンス管理 ─────────────────────────────────────────────────────
_ipc_sock: "socket.socket | None" = None  # GC防止のためグローバル保持

def _acquire_single_instance() -> bool:
    """True = 最初のインスタンス（起動継続）。
    False = 既存インスタンスに「表示」を送信済み → 呼び出し元はすぐ終了すべき。"""
    global _ipc_sock
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
        s.bind(("127.0.0.1", _SINGLE_INSTANCE_PORT))
        s.listen(1)
        _ipc_sock = s
        return True
    except OSError:
        # 既存インスタンスに「ウィンドウを表示」を送る
        try:
            s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s2.settimeout(2)
            s2.connect(("127.0.0.1", _SINGLE_INSTANCE_PORT))
            s2.sendall(b"show\n")
            s2.close()
        except Exception:
            pass
        return False

def _start_ipc_listener(app: App) -> None:
    """IPC接続を待機し「show」を受け取ったらウィンドウを前面に出す。"""
    def _listen():
        while _ipc_sock:
            try:
                conn, _ = _ipc_sock.accept()
                try:
                    data = conn.recv(64)
                finally:
                    conn.close()
                if b"show" in data:
                    app.after(0, app._show_window)
                elif b"quit" in data:   # アンインストーラーから（--uninstall-cleanup）
                    app.after(0, app._quit_app)
            except Exception:
                break  # ソケットが閉じられた（アプリ終了）
    threading.Thread(target=_listen, daemon=True).start()


UNINSTALL_CLEANUP_ARG = "--uninstall-cleanup"


def _run_uninstall_cleanup() -> int:
    """アンインストーラーから呼ばれる。動いているサーバーを終了させ、ルーターに開けた
    転送を消す。何が起きてもアンインストールは止めない（常に0を返す）。"""
    try:   # 動いていれば終了してもらう（終了処理の中でも転送を閉じる）
        s = socket.create_connection(("127.0.0.1", _SINGLE_INSTANCE_PORT), timeout=2)
        s.sendall(b"quit\n")
        s.close()
        # 終了まで待つ（フォルダのロックファイルは終了時に閉じられ、閉じるまで消せない）
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                FOLDER_LOCK_PATH.unlink(missing_ok=True)
                break
            except OSError:
                time.sleep(0.3)
    except OSError:
        pass
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                _upnp_cleanup_for_uninstall(cfg)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    if UNINSTALL_CLEANUP_ARG in sys.argv[1:]:
        sys.exit(_run_uninstall_cleanup())
    if not _acquire_single_instance():
        sys.exit(0)
    # 起動中にフォルダごと移動されると、設定の保存先を見失ったまま動き続けてしまう。
    # Windowsに移動を拒否させておく（取れなくても起動は続ける）。
    if not _acquire_folder_lock():
        _log_queue.put("[注意] フォルダのロックを取得できませんでした。"
                       "起動中はこのフォルダを移動しないでください。")
    # フォルダごと移動されると .lnk の絶対パスが古いままになるので、ここで直す。
    # (_log_queueに積んだ分はGUIが立ち上がってから表示される)
    try:
        if autostart_repair_if_stale():
            _log_queue.put("[自動起動] 登録先が古かったので、今の場所に登録し直しました。")
    except Exception as e:   # 自動起動の修復失敗で起動そのものを止めない
        _log_queue.put(f"[自動起動] 登録の確認に失敗しました: {e}")
    app = App()
    _start_ipc_listener(app)
    app.mainloop()
