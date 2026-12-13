"""reader.py — ファイル（Excel / CSV）を読む部品。

このファイルだけは、アプリ本体（core.py）を読み込まずに単独で動く。分けた理由は2つ。

  ・読み方を1か所にする。アプリの中で読むときも、別のプロセスで読むときも、同じ read_frame を通る
    （どこで読んでも、取り込まれる中身が同じになるようにするため）
  ・別のプロセスを軽くする。core.py を丸ごと読み込むと起動に4秒以上かかり、メモリも大きい。
    このファイルが読み込むのは pandas と openpyxl だけ（起動は1秒弱・待っている間は約80MB）

使われ方は3通り。

  1. reader.read_frame(...)             その場で読む（core の read_table がこれを呼ぶ）
  2. reader.Pool(数, 秒).ask(...)        読む用のプロセスに頼む（質問のときの取り込み直しで、
                                        書き換わったファイルが複数あるときに core が使う）
  3. python reader.py --serve           読む用のプロセスとして動く（2 が起動する。手で起動するものではない）

読む用のプロセスは「速くするためだけ」のもの。起動できない・途中で落ちた・読めなかった、のどれでも
呼び出し側（core）はその場で読み直すので、結果は変わらない。
"""
from __future__ import annotations

import os
import pickle
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path

import pandas as pd

# CSVの文字コード。上から順に試す。
CSV_ENCODINGS = ["utf-8-sig", "cp932", "utf-8", "shift_jis", "euc_jp"]


class ReadError(Exception):
    """読めなかった理由（画面にそのまま出せる日本語）。"""


# =============================================================================
# 読む（アプリの中でも、読む用のプロセスの中でも、ここを通る）
# =============================================================================

def read_frame(path, sheet: str | None = None, header_row: int = 0,
               encoding: str | None = None, nrows: int | None = None,
               delimiter: str | None = None) -> pd.DataFrame:
    """ファイルを DataFrame として読む。

    header_row は0始まり。見出しが2行目にあるなら 1 を渡す。
    delimiter は CSV/TSV/TXT 用。None なら .tsv はタブ、それ以外は自動判定。
    許可フォルダの中か・大きすぎないかは、呼ぶ前に core 側（check_readable）が確かめる。
    自分で分かる理由は ReadError で、pandas や OS の例外はそのまま投げる（日本語への言い換えは core 側）。
    """
    path = Path(path)
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        df = pd.read_excel(path, sheet_name=sheet or 0, header=header_row,
                           nrows=nrows, dtype=object)
    else:
        if path.stat().st_size == 0:
            raise ReadError(f"{path.name} の中身が空です（0バイト）。")
        sep = delimiter if delimiter else ("\t" if ext == ".tsv" else None)
        last = None
        for enc in ([encoding] if encoding else CSV_ENCODINGS):
            try:
                df = pd.read_csv(path, header=header_row, nrows=nrows, dtype=object,
                                 sep=sep, engine="python", encoding=enc)
                break
            except UnicodeDecodeError as e:
                last = e
        else:
            raise ReadError(
                f"{path.name} の文字コードを判定できませんでした。テキスト（CSV）ではないか、"
                "壊れている可能性があります。UTF-8 か Shift_JIS で保存し直してください。"
                f"（{last}）")
    if df.empty and not len(df.columns):
        raise ReadError(f"{path.name} の中身が空のようです（見出し行の指定を確認してください）。")
    return df


# =============================================================================
# 親と読む用のプロセスのやり取り（長さ8バイト＋中身。中身は pickle）
#
# やり取りの相手は、このファイルを自分で起動した子プロセスだけ（外から届くデータは通さない）。
# =============================================================================

def _send(stream, obj) -> None:
    data = pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL)
    stream.write(struct.pack("<Q", len(data)))
    stream.write(data)
    stream.flush()


def _recv(stream):
    head = stream.read(8)
    if len(head) < 8:
        raise EOFError("相手が閉じました")
    size = struct.unpack("<Q", head)[0]
    data = stream.read(size)
    if len(data) < size:
        raise EOFError("途中で切れました")
    return pickle.loads(data)


# =============================================================================
# 読む用のプロセスの中身（python reader.py --serve）
# =============================================================================

def _serve() -> None:
    """頼まれたファイルを読んで返す、を親が閉じるまで繰り返す。"""
    inp = os.fdopen(os.dup(0), "rb")
    out = os.fdopen(os.dup(1), "wb")
    # 読む部品が何かを標準出力に書いても返事に混ざらないよう、標準出力の行き先を標準エラーへ向け直す
    try:
        os.dup2(2, 1)
    except OSError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
    try:
        import openpyxl  # noqa: F401  最初の Excel で待たせないよう、先に読み込んでおく
    except Exception:
        pass
    _send(out, "ready")                     # 読む準備ができた合図
    while True:
        try:
            req = _recv(inp)
        except EOFError:
            return                          # 親が閉じた（アプリの終了・待機の打ち切り）
        try:
            res = ("ok", read_frame(**req))
        except ReadError as e:
            res = ("error", str(e))
        except Exception as e:
            res = ("error", f"{type(e).__name__}: {e}")
        try:
            _send(out, res)
        except (BrokenPipeError, OSError):
            return                          # 親がいなくなった
        res = None                          # 読んだ中身を、次に頼まれるまで持ち続けない


# =============================================================================
# 読む用のプロセスの集まり（親の側）
# =============================================================================

def _quiet() -> dict:
    """読む用のプロセスを、画面（黒い窓）を出さずに起こすための引数。"""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _stop(proc) -> None:
    """読む用のプロセスを終わらせる（入口を閉じれば自分で終わる。終わらなければ止める）。"""
    for s in (proc.stdin, proc.stdout):
        try:
            s.close()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass


class Pool:
    """読む用のプロセスの集まり。

    ・必要になったときに起動する（起動は裏で行う。待たせない）
    ・使われないまま idle_sec 秒たったプロセスは終了する（0 なら終了させない）
    ・同時に動かすのは size 個まで
    """

    #: 起動に失敗したあと、次に起動を試すまでの秒数（失敗するたびに起動し続けないため）
    RETRY_SEC = 60

    def __init__(self, size: int, idle_sec: float = 600):
        self.size = max(0, int(size))
        self.idle_sec = max(0.0, float(idle_sec))
        self.started = 0                    # これまでに起動した数（確かめる用）
        self.served = 0                     # これまでに読んで返した数（確かめる用）
        self._lock = threading.Lock()
        self._idle: list = []               # 準備ができて待っているプロセス [(プロセス, 最後に使った時刻)]
        self._starting = 0                  # 起動している最中の数
        self._busy = 0                      # 読んでいる最中の数
        self._timer = None
        self._closed = False
        self._retry_at = 0.0

    def ask(self, **kwargs) -> Future | None:
        """待っているプロセスがあれば読ませて、結果の受け皿（Future）を返す。

        待っているプロセスが無ければ None を返す（呼び出し側はその場で読む）。そのとき、まだ枠が
        あればプロセスを1つ裏で起動しておく（次に頼まれたときに使える）。
        受け皿の中身は ("ok", DataFrame) / ("error", 理由) / ("lost", 理由)。
        kwargs は read_frame の引数（path は文字列で渡す）。
        """
        with self._lock:
            if self._closed or self.size <= 0:
                return None
            proc = None
            while self._idle:
                p = self._idle.pop()[0]     # いちばん最近使ったものから使う（古いものは待機の期限で終わる）
                if p.poll() is None:
                    proc = p
                    break
            if proc is None:
                self._start_locked()
                return None
            self._busy += 1
        fut: Future = Future()
        threading.Thread(target=self._read, args=(proc, kwargs, fut),
                         name="reader-read", daemon=True).start()
        return fut

    def counts(self) -> dict:
        """いまの数（待っている・起動中・読んでいる最中）。"""
        with self._lock:
            return {"idle": sum(1 for p, _ in self._idle if p.poll() is None),
                    "starting": self._starting, "busy": self._busy}

    def close(self) -> None:
        """全部終わらせる（アプリの終了時・設定が変わったとき）。"""
        with self._lock:
            self._closed = True
            procs = [p for p, _ in self._idle]
            self._idle = []
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        for p in procs:
            _stop(p)

    # --- ここから下は中の仕組み ---

    def _start_locked(self) -> None:
        if (self._starting + self._busy + len(self._idle) >= self.size
                or time.monotonic() < self._retry_at):
            return
        self._starting += 1
        threading.Thread(target=self._start, name="reader-start", daemon=True).start()

    def _start(self) -> None:
        proc, ok = None, False
        try:
            proc = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--serve"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, **_quiet())
            ok = _recv(proc.stdout) == "ready"
        except Exception as e:
            print(f"[reader] 読む用のプロセスを起動できませんでした（その場で読みます）: {e}")
        with self._lock:
            self._starting -= 1
            keep = ok and not self._closed
            if keep:
                self.started += 1
                self._idle.append((proc, time.monotonic()))
                self._arm_locked()
            elif not ok:
                self._retry_at = time.monotonic() + self.RETRY_SEC
        if not keep and proc is not None:
            _stop(proc)

    def _read(self, proc, kwargs: dict, fut: Future) -> None:
        try:
            _send(proc.stdin, kwargs)
            res = _recv(proc.stdout)
            alive = True
            if not (isinstance(res, tuple) and len(res) == 2 and res[0] in ("ok", "error")):
                res, alive = ("lost", "返事の形が違います"), False
        except Exception as e:
            res, alive = ("lost", f"{type(e).__name__}: {e}"), False
        with self._lock:
            self._busy -= 1
            keep = alive and not self._closed
            if keep:
                self.served += 1
                self._idle.append((proc, time.monotonic()))
                self._arm_locked()
        if not keep:
            _stop(proc)
        fut.set_result(res)

    def _arm_locked(self) -> None:
        """待っているプロセスのうち、いちばん古いものの期限に目覚ましを掛ける。"""
        if self.idle_sec <= 0 or self._timer is not None or self._closed or not self._idle:
            return
        oldest = min(t for _, t in self._idle)
        wait = max(0.05, oldest + self.idle_sec - time.monotonic())
        self._timer = threading.Timer(wait, self._reap)
        self._timer.daemon = True
        self._timer.start()

    def _reap(self) -> None:
        """使われないまま期限が過ぎたプロセスを終わらせる。"""
        now = time.monotonic()
        with self._lock:
            self._timer = None
            old = [p for p, t in self._idle if now - t >= self.idle_sec]
            self._idle = [(p, t) for p, t in self._idle if now - t < self.idle_sec]
            self._arm_locked()
        for p in old:
            _stop(p)


if __name__ == "__main__":
    if sys.argv[1:] == ["--serve"]:
        _serve()
    else:
        sys.stderr.write("このファイルは単体では使いません"
                         "（アプリが、ファイルを読む用のプロセスとして起動します）。\n")
        sys.exit(2)
