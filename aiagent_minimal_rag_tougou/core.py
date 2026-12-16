"""core.py — アプリ本体（土台・データと画面）。

ファイルは6本。

  core.py    土台・データ（db / catalog / importer / jobs / chats …）と
             画面（Flask のルート11本）、起動とCLI
  brain.py   AI・分析（llm / tools / rag / models / グラフ / Excel / PowerPoint）
  assets.py  画面の素材（HTML・CSS・JS。ロジックは無い）
  config.py  設定
  auth.py    ログイン
  reader.py  ファイル（Excel / CSV）を読む部品。別のプロセスでも同じものを使うので、
             このファイル（core.py）を読み込まずに単独で動くようにしてある

起動とCLIはこのファイル（末尾の「起動」セクション参照）:
  python core.py                 ← 通常はこれで起動する
  python core.py users <...>     ユーザー管理CLI（list / add / passwd / remove）
  python core.py refresh <...>   定期取り込みCLI（--all / --job <ID> / --list）
  python core.py selftest        SQLガードのセルフテスト

読み込みの順に意味がある:

  1. 土台・データをこのファイルで定義する
  2. 自分自身を元のモジュール名（db / catalog / chats …）で sys.modules に登録する
  3. import brain（brain の中の `import db` はここへ戻ってくる）
  4. 画面をこのファイルで定義する（llm / tools は brain のものを使う）

統合前と同じく `import db` / `db.run_select(...)` と書けるよう、
それぞれのファイルを元のモジュール名でも参照できるよう登録している。
そのため呼び出し側のコードは統合前のまま動く。

このファイルに残っている元のファイル:
  run.py（起動口）
  web.py（画面・ルーティング）と web/ の11モジュール
  db.py / filecheck.py / chats.py / history.py / catalog_history.py
  prefs.py / catalog.py / verify.py / sqlusage.py
  importer.py / jobs.py / scheduler.py / cleanup.py
  manage_users.py / refresh.py（CLI）
"""
from __future__ import annotations

import sys as _sys

# 元のモジュール名でも import できるようにする（呼び出し側を変えないため）
# ここに挙げた名前の中身は、このファイル（土台・データと画面）にある。
# AI・分析側の名前（llm / tools / rag / models / charts …）は brain.py が
# 自分自身を登録する。下の「import brain」より後なら、そちらも使える。
for _alias in ("db", "filecheck", "chats", "history", "catalog_history",
               "prefs", "catalog", "verify", "sqlusage", "importer",
               "jobs", "scheduler", "cleanup", "web"):
    _sys.modules[_alias] = _sys.modules[__name__]
del _alias

# 直起動（python core.py）だとこのモジュール名は "__main__" になる。
# "core" も同じ実体に向けておかないと、あとから import core が走ったときに
# 同じファイルがもう1回読み込まれ、スケジューラ等が二重に立つ。
# ファイルが3本に分かれたので、brain を読み込むより前にここで済ませる。
_sys.modules.setdefault("core", _sys.modules[__name__])

# 画面の素材（HTML・CSS・JS）。ロジックが無く量だけ多いので別ファイル。
from assets import STATIC_FILES, TEMPLATES  # noqa: E402,F401


# ==========================================================================
# ===== 元 db.py
# SQLite アクセス層（複数DB対応）。
#
# data/ フォルダの .db ファイルを列挙し、選択されたDB群を読み取り専用で
# ATTACH した1つの接続に対して SELECT を実行する。複数DBを選択した場合は
# `エイリアス.テーブル名` でファイルをまたいだ JOIN が可能。
#
# 最重要: ユーザー(LLM)が生成したSQLは SELECT のみ 実行を許可する。
# 多層防御で守る:
#   1. 構文チェック   : 単一ステートメント / SELECT・WITH で始まる / 書込キーワード禁止
#   2. 読み取り専用接続: mode=ro で ATTACH するのでそもそも書込不可
#   3. オーソライザ    : SQLite の authorizer で SELECT/READ 以外を DENY
#   4. タイムアウト    : progress handler で暴走クエリを中断
# ==========================================================================
import re
import sqlite3
import time
from pathlib import Path

import config

# --- data/ フォルダのDBファイル ----------------------------------------------

def list_db_files() -> list[Path]:
    """data/ 直下の .db ファイル一覧（名前順）。"""
    if not config.DATA_DIR.exists():
        return []
    return sorted(p for p in config.DATA_DIR.glob("*.db") if p.is_file())


def path_for(name) -> Path:
    """画面から渡されたDB名を data/ の実ファイルに解決する。

    名前を data/ に連結するのではなく、列挙済みの一覧から名前が一致するものを
    探す。こうしておくと "../" のような指定が入っても data/ の外には出ない。
    """
    target = Path(str(name or "")).name          # ディレクトリ部分は捨てる
    for p in list_db_files():
        if p.name == target:
            return p
    raise FileNotFoundError(f"DBが見つかりません: {name}")


# 記号と空白だけを潰す。日本語などのマルチバイト文字はそのまま残す
# （SQLiteは非ASCIIの識別子をクオート無しで扱えるので、"売上.db" は 売上.受注 と書ける）。
# ここでASCIIだけに絞ると「店舗マスタ」が "_____" になり、
# 複数の日本語DBを選んだときに区別できなくなる。
_ALIAS_BAD = re.compile(r"[^\w]", re.UNICODE)
_RESERVED_ALIASES = {"main", "temp"}


def alias_for(path: Path) -> str:
    """ファイル名から SQL で使うエイリアス名（英数字と_のみ）を作る。"""
    a = _ALIAS_BAD.sub("_", Path(path).stem)
    if not a or a[0].isdigit():
        a = "db_" + a
    if a.lower() in _RESERVED_ALIASES:
        a += "_db"
    return a


def aliases_for(paths: list[Path]) -> list[str]:
    """複数ファイルに一意なエイリアスを割り当てる（衝突時は連番を付ける）。"""
    result: list[str] = []
    used: set[str] = set()
    for p in paths:
        a = alias_for(p)
        base, n = a, 2
        while a.lower() in used:
            a = f"{base}_{n}"
            n += 1
        used.add(a.lower())
        result.append(a)
    return result


# --- 接続ヘルパ ---------------------------------------------------------------

def _ro_uri(path) -> str:
    return Path(path).resolve().as_uri() + "?mode=ro"


def connect_ro(path) -> sqlite3.Connection:
    """単一DBへの読み取り専用接続（プロファイリング用）。

    timeout は取り込み側（書き込み接続）と同じ 30 秒。既定の 5 秒だと、
    大きな表の全件入れ替えのコミット中に当たった読み取りが database is locked で落ちる。
    """
    return sqlite3.connect(_ro_uri(path), uri=True, timeout=30)


# SQLiteが同時にATTACHできる数の上限（既定10）。main を1つ使うので実質これだけ。
MAX_ATTACHED = 10


def connect_scope(paths_aliases: list[tuple]) -> sqlite3.Connection:
    """空の :memory: を main とし、各DBを読み取り専用で ATTACH した接続を作る。

    paths_aliases: [(path, alias), ...]
    """
    if len(paths_aliases) > MAX_ATTACHED:
        raise ValueError(
            f"1つのSQLで扱えるDBは{MAX_ATTACHED}個までです"
            f"（この問い合わせは{len(paths_aliases)}個を必要としています）。SQLiteの制限です。"
            "テーブル名を『DB名.テーブル名』の形で書けば、実際に使うDBだけを繋ぐので"
            "多くの場合はこの制限に当たりません。")
    # 取り込み（書き込み）と重なったときに 5 秒（SQLite の既定）で諦めないよう、
    # 読み取り用の接続（connect_ro）と同じ 30 秒待つ。同じ待ち時間にしないと、
    # 表の一覧の作り直しは耐えるのに、利用者の問い合わせだけが「database is locked」になる
    conn = sqlite3.connect("file::memory:", uri=True, timeout=30)
    # 暗黙のトランザクションを使わない（autocommit）。Python の sqlite3 は INSERT の前に勝手に
    # BEGIN を張り、COMMIT するまで ATTACH した本番 DB の共有ロックを握り続ける。
    # 「結合を探す」のように一時表へ INSERT しながら長く読む処理がそれをやると、その間
    # ビューの削除や取り込み（書き込み）が「database is locked」で失敗する
    conn.isolation_level = None
    for path, alias in paths_aliases:
        # alias は英数字と_のみに正規化済みなので識別子として安全
        conn.execute(f'ATTACH DATABASE ? AS "{alias}"', (_ro_uri(path),))
    return conn


def dbs_named_in(sql: str) -> list[str]:
    """SQLが「エイリアス.」の形で名指ししているDBファイル名。"""
    out = []
    for p in list_db_files():
        a = alias_for(p)
        if a and re.search(r'(?<![\w."])' + re.escape(a) + r'\s*\.', sql, re.IGNORECASE):
            out.append(p.name)
    return out


def widen_scope(sql: str, scope: list[dict]) -> list[dict]:
    """SQLが必要とするDBを、選ばれていなくても繋ぐ。

    ユーザー定義ツールは作った人がDBを意識せずに書くので、SQLが別DBに入ることがある。
    選択中のDBだけを繋ぐと、正しいツールが "no such table" で落ちる。
    読むだけであり、DBの選択はもともと「見る範囲を絞る」ためのもので
    アクセス制御ではない（README参照）ため、必要なものは繋いでよい。

    ATTACH の上限があるので、そこで打ち止める（超えた分は元のエラーで気づける）。
    """
    out = list(scope or [])
    have = {str(s.get("alias") or "").lower() for s in out}
    for p in list_db_files():
        if len(out) >= MAX_ATTACHED:
            break
        a = alias_for(p)
        if a.lower() in have:
            continue
        if re.search(r'(?<![\w."])' + re.escape(a) + r'\s*\.', sql, re.IGNORECASE):
            out.append({"path": str(p), "alias": a, "name": p.name, "tables": None})
            have.add(a.lower())
    return out


def narrow_scope(sql: str, scope: list[dict]) -> list[dict]:
    """そのSQLに関係するDBだけに絞る。

    選択中のDBを全部つなぐ必要はない。SQLiteは一度に10個までしかATTACHできないので、
    11個以上選んでいると、2つのテーブルを見るだけの問い合わせも実行できなくなっていた。
    「エイリアス.テーブル」で名指しされたDBと、修飾なしのテーブル名が一致するDBだけを残す。

    どちらでも判断できないときは、今までどおり全部を返す（勝手に減らして
    「no such table」にするより、元の分かりやすいエラーの方がよい）。
    """
    if len(scope) <= 1:
        return scope

    picked, seen = [], set()

    def add(s):
        key = str(s.get("path"))
        if key not in seen:
            seen.add(key)
            picked.append(s)

    # 名指しされているDB（複数DBを選んでいるときは必ずこの形で書かせている）
    for s in scope:
        alias = str(s.get("alias") or "")
        if alias and re.search(r'(?<![\w."])' + re.escape(alias) + r'\s*\.',
                               sql, re.IGNORECASE):
            add(s)
    # 修飾なしのテーブル名で参照されているDB。上と混在したSQLでも取りこぼさない
    for s in scope:
        for t in (s.get("tables") or []):
            if re.search(r'(?<![\w."])' + re.escape(str(t)) + r'(?![\w"])',
                         sql, re.IGNORECASE):
                add(s)
                break

    return picked[:MAX_ATTACHED] if picked else scope


# --- SELECT 専用ガード --------------------------------------------------------

# replace はここに入れない。SQLite の replace(X,Y,Z) は文字列関数で、
# 「株式会社」を落とすといった用途でごく普通に使う。書き込みになるのは
# REPLACE INTO の形だけなので、それは下で別に見る。
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|attach|detach|"
    r"reindex|vacuum|pragma|grant|revoke|begin|commit|rollback|savepoint|merge)\b",
    re.IGNORECASE,
)
_REPLACE_INTO = re.compile(r"\breplace\s+into\b", re.IGNORECASE)

#: SQLite自身の管理表と、その代わりになる仕組み。
#: sqlite_master には全テーブル・全ビューの名前とCREATE文が入っているので、
#: 読めると「対象から外した表」の名前と定義まで見えてしまう。
_SCHEMA_TABLE = re.compile(r"\bsqlite_(master|schema|temp_master|temp_schema|"
                           r"sequence|stat\d*)\b|\bpragma_\w+", re.IGNORECASE)

#: 文字列リテラルと引用符付き識別子。'' や "" のエスケープも1つの塊として食う。
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`|\[[^\]]*\]")


def _strip_sql_comments(sql: str) -> str:
    """コメントを外す。**必ず _blank_quoted を通した後に呼ぶこと。**

    生のSQLに当てると、値の中の -- や /* */ まで消してしまう。
    """
    sql = re.sub(r"--[^\n]*", " ", sql)                     # 行コメント
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)   # ブロックコメント
    return sql


def _trim_tail(sql: str) -> str:
    """前後の空白と、末尾に並んだ ';' を落とす。"""
    return sql.strip().rstrip(";").strip()


def _blank_quoted(sql: str) -> str:
    """引用符で囲まれた中身を空にした、検査用のコピーを作る。

    キーワードや ';' をそのまま探すと、値の中の文字まで拾ってしまう。
    WHERE status = 'delete' や WHERE note = ';' が「危険なSQL」として
    弾かれていた。実行するのは元のSQLで、これは検査にしか使わない。
    """
    return _QUOTED.sub(lambda m: m.group(0)[0] + m.group(0)[-1], sql)


def validate_select(sql: str) -> str:
    """SELECT文として安全か検証し、整形済みSQLを返す。問題があれば ValueError。

    実行するのは「コメントを残したままの元のSQL」。コメント除去は検査用の
    コピーにしか使わない。値の中の -- や /* */ まで消してしまうため:
      SELECT '2024/*x*/end'      → 除去すると '2024 end' になり、黙って値が変わる
      WHERE note = 'foo -- bar'  → 除去すると引用符が閉じず構文エラーになる
    除去の順序も逆にできない。先に引用符の中身を空にしてからコメントを外す。
    そうしないと、リテラルの中の -- をコメントの開始と誤認する。
    """
    if not sql or not sql.strip():
        raise ValueError("SQLが空です。")
    cleaned = _trim_tail(sql)
    if not cleaned:
        raise ValueError("実行可能なSQLがありません。")
    # 検査用: 引用符の中身を空に → その上でコメントを外す → 末尾の ; を落とす
    probe = _trim_tail(_strip_sql_comments(_blank_quoted(cleaned)))
    if not probe:
        raise ValueError("実行可能なSQLがありません。")
    if ";" in probe:
        raise ValueError("複数ステートメントは実行できません(SELECT文を1つだけ指定してください)。")
    low = probe.lower()
    if not (low.startswith("select") or low.startswith("with")):
        raise ValueError("SELECT文(または WITH ... SELECT)のみ実行できます。")
    m = _FORBIDDEN.search(probe) or _REPLACE_INTO.search(probe)
    if m:
        raise ValueError(f"書き込み・DDL系のキーワード '{m.group(0)}' は使用できません。読み取り専用です。")
    m = _SCHEMA_TABLE.search(probe)
    if m:
        # ここはLLMにも返る文面。代わりに何を見ればよいかまで書く
        raise ValueError(
            f"SQLiteの管理表 '{m.group(0)}' は読めません。"
            "テーブルの一覧・列の名前・型は、データカタログの説明として"
            "すでに渡されています。そちらを見てください。")
    return cleaned


# SQLite オーソライザで許可するアクション
_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
for _name in ("SQLITE_RECURSIVE",):  # 環境によって存在しない場合がある
    if hasattr(sqlite3, _name):
        _ALLOWED_ACTIONS.add(getattr(sqlite3, _name))


def _names_in(text: str, name: str) -> bool:
    r"""その文章（SQL）が、この名前を1語として挙げているか。

    表名は日本語を含むので \w は Unicode のまま使う。英数字だけで境界を見ると
    「品質__x」が「高品質__x」の一部に当たる。
    """
    # SQLの識別子は大小を区別しない。区別して探すと、定義に 品質__CLAIMS と
    # 書かれたビューの元表が「読んでよい表」に入らず、読んだ瞬間に断られる
    return bool(re.search(r'(?<![\w."])"?' + re.escape(name) + r'"?(?![\w])',
                          text, re.IGNORECASE))


def _view_closure(conn, aliases: list, allowed: set | None, sql: str = "") -> set:
    """このSQLが名指ししているビューの定義が、たどり着く表・ビューを全部集める。

    ビューは実体を持たないので、読むと必ず元の表でも SQLITE_READ が飛ぶ。
    ビューがビューを参照することもあるため、増えなくなるまでたどる。

    sql を渡すと、**そのSQLに名前が出てくるビュー**からだけたどる。
    ビューは名前を書かなければ読めないので、名前が出てこないなら元表を通す
    理由が無い。ここを絞らないと、入れ子のビューのために開けてある穴
    （列名が空の READ を通す）から、対象外の表の COUNT(*) が読めてしまう。
    """
    if not allowed:
        return set()
    views: dict = {}          # ビュー名 → 定義SQL
    names: set = set()        # 表とビューの全名前
    for a in aliases:
        try:                  # alias は英数字と_のみに正規化済み
            rows = conn.execute(
                f'SELECT name, type, sql FROM "{a}".sqlite_master '
                f"WHERE type IN ('table','view')").fetchall()
        except sqlite3.Error:
            continue
        for n, t, body in rows:
            names.add(str(n))
            if t == "view":
                views[str(n)] = str(body or "")
    out: set = set()
    todo = [v for v in allowed if v in views and (not sql or _names_in(sql, v))]
    seen: set = set()
    while todo:
        v = todo.pop()
        if v in seen:
            continue
        seen.add(v)
        body = views.get(v, "")
        for n in names:
            if n == v or n in out:
                continue
            if _names_in(body, n):
                out.add(n)
                if n in views:
                    todo.append(n)
    return out


def _make_authorizer(allowed: set | None, via_view: set | None = None):
    """SELECT専用ガード。allowed を渡すと、その表以外は読ませない。

    サイドバーで対象から外した表を、SQLiteが実際に読む一歩手前で止める。
    プロンプトから消すだけでは、AIが名前を覚えている・推測できる場合に
    読めてしまうため、最後の関門はデータ層に置く。

    via_view は「許可したビューが内部で読む表」。ここに入っている表は
    ビュー経由のときだけ通す（第5引数 trigger にビュー名が入るのが目印）。
    無条件に通すと、対象から外した表を直に名指しして読めてしまう。
    """
    # SQLiteは「SQLに書かれたとおりの綴り」で名前を渡してくる。ビューの定義が
    # 品質__CLAIMS と書いていれば、許可の一覧に 品質__claims があっても
    # そのままでは一致しない。SQLが同じ表として扱うものは、ここでも同じとみなす
    allow_ci = None if allowed is None else {str(x).lower() for x in allowed}
    via_ci = {str(x).lower() for x in (via_view or ())}

    def _authorizer(action, arg1, arg2, db_name, trigger):
        if action not in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_DENY
        # SQLite自身の管理表（sqlite_master など）は、絞り込みの有無によらず読ませない。
        # 全テーブル・全ビューの名前とCREATE文が入っているので、読めると
        # 「対象から外した表」の存在と定義が分かってしまう。
        # 内部の解決には使われない（普通のSELECTでもビュー経由でも飛んでこないことを実測）。
        if action == sqlite3.SQLITE_READ and str(arg1 or "").startswith("sqlite_"):
            return sqlite3.SQLITE_DENY
        # SQLITE_READ は (テーブル名, 列名)。対象外の表なら止める
        if allowed is not None and action == sqlite3.SQLITE_READ and arg1:
            name = str(arg1).lower()
            if name in allow_ci:
                return sqlite3.SQLITE_OK
            # ビューの中身を読んでいる最中だけ、その定義が使う表を通す。
            # 列名が空の READ は「その表を参照する」ことの照会で、値は読まない
            # （COUNT(*) や入れ子のビューの解決で trigger 無しに飛んでくる）。
            # これも via_view に入っている名前に限って通す。
            if via_ci and name in via_ci and (trigger or not arg2):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return _authorizer


# SQLiteに無い関数 → 代わりに使うもの。
# エラーメッセージにこれを添えないと、LLMは同じ関数で何度も書き直す。
_MISSING_FUNC_HINTS = {
    "stddev": "analyze_stats(method='describe')", "stdev": "analyze_stats(method='describe')",
    "stddev_samp": "analyze_stats(method='describe')",
    "variance": "analyze_stats(method='describe')", "var_samp": "analyze_stats(method='describe')",
    "median": "analyze_stats(method='describe')",
    "percentile": "analyze_stats(method='describe')",
    "percentile_cont": "analyze_stats(method='describe')",
    "percentile_disc": "analyze_stats(method='describe')",
    "corr": "analyze_stats(method='correlation')",
    "regr_slope": "regression", "stddev_pop": "analyze_stats(method='describe')",
    "sqrt": "analyze_stats か advanced 系のツール",
    "power": "掛け算で書き換える（x*x など）",
    "date_trunc": "strftime('%Y-%m', 列) など strftime を使う",
    "now": "date('now') / datetime('now')",
    "year": "strftime('%Y', 列)", "month": "strftime('%m', 列)",
    "day": "strftime('%d', 列)", "concat": "|| で連結する",
    "ifnull_": "IFNULL は使える", "listagg": "group_concat",
    "string_agg": "group_concat", "top": "LIMIT",
}


def explain_error(e: Exception) -> str:
    """SQLの失敗を、次に何をすればよいかまで書いた文にする。"""
    msg = str(e)
    m = re.search(r"no such function:\s*([A-Za-z_0-9]+)", msg)
    if m:
        fn = m.group(1)
        hint = _MISSING_FUNC_HINTS.get(fn.lower())
        if hint:
            return (f"{msg} … SQLite には {fn}() がありません。"
                    f"SQLで書き直そうとせず、{hint} を使ってください。")
        return (f"{msg} … SQLite には {fn}() がありません。"
                "標準のSQLite関数だけで書き直すか、専用の分析ツールを使ってください。")
    m = re.search(r"no such column:\s*(\S+)", msg)
    if m:
        return (f"{msg} … 列名が違います。describe_table でテーブルの列を確認してから"
                "書き直してください（推測で列名を作らないこと）。")
    if "syntax error" in msg:
        return (f"{msg} … SQLite で解釈できない書き方です。"
                "ウィンドウ関数の一部・WITHIN GROUP・PIVOT などは使えません。"
                "集計や統計は専用ツール（pivot_table / analyze_stats）に任せてください。")
    return msg


def run_select(sql: str, scope: list[dict], max_rows: int | None = None,
               timeout_s: int | None = None, params: dict | None = None):
    """検証済みSELECTを、選択スコープのDB群に対して実行する。

    scope:  [{"path": str, "alias": str, "tables": [...]}, ...]
            tables があれば、その表しか読めない（利用者がサイドバーで
            対象から外した表を、ここで確実に止める）
    params: バインド変数（:name）に渡す値。値はSQL文字列に埋め込まれず
            プレースホルダ経由で渡るため、SQLインジェクションは起こらない。
    戻り値: (columns, rows, truncated)
    """
    if not scope:
        # ここはLLMにも返る文面。DBの用意を促すだけだと、AIは「出力できません」と
        # 答えて止まってしまう。DBに無いデータを出す道（rows）があることを教える。
        raise ValueError(
            "対象のDBがありません。SQLは実行できません。"
            "出力したい内容が手元にある（文書を調べた・自分で整理した）なら、"
            "sql の代わりに rows で表をそのまま渡して呼び直すこと。"
            "DBのデータが必要なら、data/ にDBを置くよう利用者に案内する。")
    safe_sql = validate_select(sql)
    max_rows = max_rows or config.MAX_RESULT_ROWS
    timeout_s = timeout_s or config.QUERY_TIMEOUT_SEC

    # 選択中のDBを全部つながない。このSQLが要るものだけを繋ぐ（ATTACHは10個まで）
    use = narrow_scope(safe_sql, scope)
    # 「読んでよい表」。scope が表を持っていないDBが1つでもあれば制限しない
    allowed: set | None = set()
    for s_ in use:
        if s_.get("tables"):
            allowed |= set(s_["tables"])
        else:
            allowed = None
            break

    conn = connect_scope([(s["path"], s["alias"]) for s in use])
    try:
        # ビューを選んでいるときは、その定義が読む表も（ビュー経由に限り）通す。
        # 接続してからでないと定義を読めないので、ここで組み立てる。
        conn.set_authorizer(_make_authorizer(
            allowed, _view_closure(conn, [s["alias"] for s in use], allowed, safe_sql)))
        start = time.time()
        conn.set_progress_handler(lambda: 1 if (time.time() - start) > timeout_s else 0, 10000)
        try:
            cur = conn.execute(safe_sql, params or {})  # 単一ステートメントのみ実行可能
        except sqlite3.Error as e:
            # 「読んでよい表」の外を触ったときの SQLite の断り文は英語で、
            # しかも「なぜ断られたか」が書かれていない（not authorized / prohibited）。
            # 実際には「その表は在るが、いまの対象に入っていない」ときに出るので、
            # 何をすればよいかまで日本語で返す（AIにもそのまま渡る文面）
            low = str(e).lower()
            if allowed is not None and ("authoriz" in low or "prohibited" in low):
                for s_ in use:
                    try:
                        fresh = profile_db(s_["path"])
                    except Exception:
                        continue
                    for t in fresh["tables"]:
                        if t in allowed:
                            continue
                        if re.search(r"(?<!\w)" + re.escape(t) + r"(?!\w)",
                                     safe_sql, re.IGNORECASE):
                            raise sqlite3.OperationalError(
                                f"テーブル '{t}' はありますが、いまの対象に入っていません"
                                "（対象から外されている、または改名・削除の直後で"
                                "対象の一覧が古いままの可能性があります）。"
                                "サイドバーの一覧でその表にチェックを入れるか、"
                                "画面を読み直してもう一度お試しください。") from e
            # 「何が悪いか」だけでなく「代わりに何を使うか」まで返す
            raise sqlite3.OperationalError(explain_error(e)) from e
        columns = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        rows = [tuple(r) for r in rows[:max_rows]]
        return columns, rows, truncated
    finally:
        conn.close()


def _sql_guard_selftest() -> int:
    """SELECT専用ガード + ATTACH横断クエリのセルフテスト（python core.py selftest で実行）。"""
    import tempfile, os

    ok_cases = [
        "SELECT 1",
        "select a.x from t a join u b on a.id=b.id",
        "WITH t AS (SELECT 1 AS a) SELECT a FROM t",
        # 文字列リテラルの中のキーワードや記号で弾かないこと
        "SELECT replace(name,'株式会社','') FROM t",
        "SELECT * FROM t WHERE x='delete me'",
        "SELECT * FROM t WHERE note=';'",
        "SELECT * FROM t WHERE s='don''t drop it'",
        'SELECT "delete" FROM t',
    ]
    ng_cases = [
        "DELETE FROM t",
        "DROP TABLE t",
        "UPDATE t SET x=1",
        "SELECT 1; DELETE FROM t",
        "INSERT INTO t VALUES(1)",
        "PRAGMA table_info(t)",
        "ATTACH DATABASE 'x.db' AS z",
        "REPLACE INTO t VALUES(1)",
        "SELECT * FROM t WHERE x='a'; DROP TABLE t",
    ]
    for s in ok_cases:
        validate_select(s)
        print("OK   ", s)
    for s in ng_cases:
        try:
            validate_select(s)
            print("!! ガードすり抜け:", s)
        except ValueError as e:
            print("BLOCK", s, "=>", e)

    # ATTACH 横断クエリ
    d = tempfile.mkdtemp()
    p1, p2 = os.path.join(d, "a.db"), os.path.join(d, "b.db")
    c = sqlite3.connect(p1); c.execute("CREATE TABLE t(id INTEGER, v TEXT)")
    c.execute("INSERT INTO t VALUES(1,'x'),(2,'y')"); c.commit(); c.close()
    c = sqlite3.connect(p2); c.execute("CREATE TABLE u(id INTEGER, w TEXT)")
    c.execute("INSERT INTO u VALUES(1,'A'),(2,'B')"); c.commit(); c.close()
    scope = [{"path": p1, "alias": "a"}, {"path": p2, "alias": "b"}]
    cols, rows, tr = run_select("SELECT t.v, u.w FROM a.t t JOIN b.u u ON t.id=u.id", scope)
    print("CROSS-DB JOIN:", cols, rows)
    # 書込は物理的に拒否されるか
    try:
        run_select("SELECT 1", scope)  # ガード通過の確認
        conn = connect_scope([(p1, "a")])
        conn.execute("INSERT INTO a.t VALUES(9,'z')")
        print("!! 読み取り専用が効いていない")
        return 1
    except sqlite3.OperationalError as e:
        print("RO-GUARD:", e)
    return 0


# ==========================================================================
# ===== 元 filecheck.py
# そのファイルが「そのまま取り込める表」かを判定する。
#
# 取り込みは 1行=1レコード / 1列=1項目 の素直な表を前提にしている。
# ところが現場のExcelは、見出しがセル結合されていたり、月が横に並んでいたり、
# 合計行が混ざっていたりする。そのまま取り込むと、列名が「Unnamed: 3」になったり、
# 合計が二重に数えられたりして、後の集計が静かに狂う。
#
# ここでは中身を読む前に形を見て、次のどれかを返す。
#   そのまま取り込める / 手直しが要る / 取り込みに向かない / 対応していない形式
#
# 判定は「取り込みボタンを押す前に気づけるようにする」ためのもので、
# 最終的に決めるのは人。だから理由と直し方を必ず添える。
# ==========================================================================
import csv
import re
from pathlib import Path

import config

#: 形を見るために読む最大行数。これ以上は見なくても判断できる。
MAX_SCAN_ROWS = 200
#: 見出し行を探す範囲（先頭から何行目まで）。
HEADER_SEARCH_ROWS = 12
#: 結合セルの調査は通常読み込みが要る（メモリを食う）ので、この大きさまで。
MERGE_CHECK_MAX_MB = 20

#: 合計・小計の行に出やすい言葉。混ざったまま取り込むと二重計上になる。
_TOTAL_WORDS = ("合計", "総計", "小計", "計", "累計", "total", "subtotal", "sum")
#: 見出しが日付・期間になっている＝横持ち（クロス表）の目印
_PERIOD_RE = re.compile(
    r"^\s*(?:"
    r"(?:19|20)\d{2}[-/年.]?(?:0?[1-9]|1[0-2])?[月]?"      # 2026-04 / 2026年4月
    r"|(?:0?[1-9]|1[0-2])月"                                # 4月
    r"|[QＱ][1-4]|第[1-4一二三四]四半期"                     # Q1 / 第1四半期
    r"|上期|下期|上半期|下半期"
    r")\s*$")


def _blank(v) -> bool:
    return v is None or str(v).strip() == ""


def _issue(level: str, text: str, fix: str = "") -> dict:
    return {"level": level, "text": text, "fix": fix}


# =============================================================================
# ファイルを「素の格子」として読む（見出しがどこかは、まだ決めつけない）
# =============================================================================

def _grid_excel(path: Path, sheet: str | None) -> tuple:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        names = list(wb.sheetnames)
        target = sheet if (sheet and sheet in names) else names[0]
        ws = wb[target]
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_SCAN_ROWS:
                break
            rows.append(list(row))
        return rows, names, target
    finally:
        wb.close()


def _merged_ranges(path: Path, sheet: str) -> list | None:
    """結合セルの範囲。読み取り専用モードでは取れないので通常読み込みする。

    大きいファイルで開くと重いので、その場合は調べずに None を返す
    （「分からなかった」と「無かった」を混同しないため）。
    """
    try:
        if path.stat().st_size > MERGE_CHECK_MAX_MB * 1024 * 1024:
            return None
    except OSError:
        return None
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=False, data_only=True)
        try:
            ws = wb[sheet] if sheet in wb.sheetnames else wb[wb.sheetnames[0]]
            return [(r.min_row, r.min_col, r.max_row, r.max_col)
                    for r in ws.merged_cells.ranges]
        finally:
            wb.close()
    except Exception:
        return None


def _grid_text(path: Path) -> tuple:
    """CSV/TSV/TXT。区切り文字と文字コードもここで見当をつける。"""
    from importer import CSV_ENCODINGS

    raw = None
    for enc in CSV_ENCODINGS:
        try:
            raw = path.read_text(encoding=enc)
            used = enc
            break
        except (UnicodeDecodeError, OSError):
            continue
    if raw is None:
        raise ValueError("文字コードを判定できませんでした（UTF-8 か Shift_JIS で保存し直してください）。")

    head = "\n".join(raw.splitlines()[:MAX_SCAN_ROWS])
    if path.suffix.lower() == ".tsv":
        delim = "\t"
    else:
        try:
            delim = csv.Sniffer().sniff(head[:4000], delimiters=",\t;|").delimiter
        except csv.Error:
            delim = "\t" if head.count("\t") > head.count(",") else ","
    rows = [r for r in csv.reader(head.splitlines(), delimiter=delim)]
    return rows, used, delim


# =============================================================================
# 形を見る
# =============================================================================

def _guess_header(rows: list) -> int:
    """見出しの行番号（0始まり）を当てる。

    「文字が並んでいて、その下に中身が続いている行」を見出しとみなす。
    タイトル行（1セルだけ埋まっている）や空行は飛ばす。
    """
    best, best_score = 0, -1.0
    for i, row in enumerate(rows[:HEADER_SEARCH_ROWS]):
        filled = [v for v in row if not _blank(v)]
        if len(filled) < 2:
            continue                       # タイトル行や空行
        below = rows[i + 1] if i + 1 < len(rows) else []
        if not [v for v in below if not _blank(v)]:
            continue                       # 下に中身が無いなら見出しではない
        texty = sum(1 for v in filled if not _looks_number(v))
        # 埋まり具合＋文字らしさ。上の行ほど見出しらしいので少し優遇する
        score = (len(filled) / max(len(row), 1)) + (texty / len(filled)) - i * 0.06
        if score > best_score:
            best, best_score = i, score
    return best


def _looks_number(v) -> bool:
    s = str(v).strip().replace(",", "")
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def _is_total_row(row: list) -> bool:
    head = " ".join(str(v) for v in row[:2] if not _blank(v)).strip().lower()
    return bool(head) and any(w in head for w in _TOTAL_WORDS)


def _analyze(rows: list, header_row: int) -> dict:
    """見出し行を決めた上で、中身の形を調べる。"""
    header = rows[header_row] if header_row < len(rows) else []
    body = rows[header_row + 1:]
    width = max((len(r) for r in rows), default=0)

    names = [("" if _blank(v) else str(v).strip()) for v in header]
    names += [""] * (width - len(names))

    empty_names = [i for i, n in enumerate(names) if not n]
    dup = sorted({n for n in names if n and names.count(n) > 1})
    period_cols = [n for n in names if n and _PERIOD_RE.match(n)]
    numeric_names = [n for n in names if n and _looks_number(n)]

    blank_rows = sum(1 for r in body if all(_blank(v) for v in r))
    total_rows = [i for i, r in enumerate(body) if _is_total_row(r)]
    ragged = sum(1 for r in body if len([v for v in r if not _blank(v)]) > len(names))
    multiline = any(isinstance(v, str) and "\n" in v for r in body[:50] for v in r)

    # 全部空の列（見出しだけあって中身が無い／見出しも中身も無い）
    empty_cols = []
    for c in range(width):
        col = [r[c] for r in body if c < len(r)]
        if col and all(_blank(v) for v in col):
            empty_cols.append(names[c] or f"{c + 1}列目")

    # 数字と文字が混ざる列（"-" や "N/A" が入ると、数値として取り込めない）
    mixed = []
    for c in range(width):
        col = [r[c] for r in body if c < len(r) and not _blank(r[c])]
        if len(col) < 4:
            continue
        nums = sum(1 for v in col if _looks_number(v))
        if 0.6 <= nums / len(col) < 1.0:
            odd = [str(v) for v in col if not _looks_number(v)][:3]
            mixed.append((names[c] or f"{c + 1}列目", odd))

    return {
        "names": names, "width": width, "body_rows": len(body),
        "empty_names": empty_names, "dup_names": dup,
        "period_cols": period_cols, "numeric_names": numeric_names,
        "blank_rows": blank_rows, "total_rows": total_rows,
        "ragged": ragged, "multiline": multiline,
        "empty_cols": empty_cols, "mixed": mixed,
    }


def _blocks(rows: list, header_row: int) -> int:
    """1シートに表がいくつ入っていそうか（空行で切れて、また見出しが始まる）。"""
    blocks, in_block, gap = 1, True, 0
    for r in rows[header_row + 1:]:
        if all(_blank(v) for v in r):
            gap += 1
            in_block = False
        else:
            if not in_block and gap >= 2:
                blocks += 1
            in_block, gap = True, 0
    return blocks


# =============================================================================
# 判定
# =============================================================================

def inspect_file(path, sheet: str | None = None) -> dict:
    """1ファイル（Excelは1シート）の形を見て、取り込めるかを判定する。

    名前を inspect ではなく inspect_file にしているのは、後ろの画面セクションが
    標準ライブラリの inspect を使うため。1ファイルに統合してスコープが1つに
    なった今、同じ名前だと後から書かれた import が勝ってこの関数が消える。
    """
    p = Path(path)
    ext = p.suffix.lower()
    out = {"file": p.name, "sheet": sheet, "sheets": [], "header_row": 0,
           "verdict": "", "issues": [], "shape": {}}

    if ext not in config.IMPORT_EXTENSIONS:
        out["verdict"] = "対応していない形式"
        out["issues"] = [_issue(
            "高", f"{ext or '拡張子なし'} は取り込みに対応していません。",
            f"扱えるのは {'、'.join(config.IMPORT_EXTENSIONS)} です。"
            "元のシステムからCSVで出し直すか、Excelで開いて「名前を付けて保存」で"
            ".xlsx か .csv にしてください。")]
        return out

    try:
        if ext in (".xlsx", ".xlsm"):
            rows, names, target = _grid_excel(p, sheet)
            out["sheets"], out["sheet"] = names, target
            merged = _merged_ranges(p, target)
        else:
            rows, enc, delim = _grid_text(p)
            merged = []
            out["encoding"] = enc
            out["delimiter"] = {"\t": "タブ", ",": "カンマ", ";": "セミコロン",
                                "|": "パイプ"}.get(delim, delim)
    except Exception as e:
        out["verdict"] = "取り込みに向かない"
        out["issues"] = [_issue("高", f"ファイルを開けませんでした: {e}",
                                "壊れているか、パスワードが掛かっている可能性があります。")]
        return out

    rows = [r for r in rows if r is not None]
    if not any(any(not _blank(v) for v in r) for r in rows):
        out["verdict"] = "取り込みに向かない"
        out["issues"] = [_issue("高", "中身が空です。", "データの入ったファイルを指定してください。")]
        return out

    header_row = _guess_header(rows)
    info = _analyze(rows, header_row)
    blocks = _blocks(rows, header_row)
    out["header_row"] = header_row
    out["shape"] = {"列数": info["width"], "読んだ行数": info["body_rows"],
                    "見出し行": header_row + 1}
    out["columns"] = info["names"]

    issues: list[dict] = []

    # --- そのままでは取り込めないもの ---------------------------------------
    if merged:
        hrow = header_row + 1                    # 1始まりの行番号にそろえる
        # 見出しの行と、そのすぐ上をまたぐ横方向の結合＝多段見出し。
        # いちばん上のタイトル行（1セルだけの飾り）は、これに含めない。
        in_header = [m for m in merged
                     if m[1] != m[3] and m[0] <= hrow and m[2] >= hrow - 1
                     and not (m[0] == m[2] == 1 and hrow > 2)]
        in_body = [m for m in merged if m[0] > hrow]
        if in_header:
            issues.append(_issue(
                "高", f"見出しがセル結合されています（{len(in_header)}箇所）。"
                      "多段の見出しは1行の列名にできません。",
                "結合を解除し、見出しを1行にまとめてください"
                "（例:「上期／4月」→「上期_4月」）。"))
        if in_body:
            issues.append(_issue(
                "高", f"データ部分にセル結合があります（{len(in_body)}箇所）。"
                      "結合されたセルは先頭以外が空になり、行が正しく揃いません。",
                "結合を解除し、空いたセルに同じ値を埋めてください。"))

    if len(info["period_cols"]) >= 3:
        issues.append(_issue(
            "高", f"月や期間が横に並んでいます（{'、'.join(info['period_cols'][:5])}…）。"
                  "いわゆるクロス表で、1行=1レコードになっていません。",
            "「年月」「値」の2列に縦持ちへ直してください"
            "（Excelなら [データ]→[パワークエリ]→[列のピボット解除]）。"))
    elif len(info["numeric_names"]) >= 3:
        issues.append(_issue(
            "高", f"見出しが数字になっています（{'、'.join(info['numeric_names'][:5])}…）。"
                  "見出し行の位置が違うか、横持ちの表の可能性があります。",
            "1行目に列名が来るようにしてください。"))

    if blocks > 1:
        issues.append(_issue(
            "高", f"1つのシートに表が{blocks}個あるように見えます（間に空行があります）。",
            "表ごとにシートを分けてください。取り込みは1シート=1テーブルです。"))

    # --- 直せば取り込めるもの ------------------------------------------------
    if header_row > 0:
        issues.append(_issue(
            "中", f"{header_row + 1}行目が見出しに見えます（1行目ではありません）。"
                  "上にタイトルや空行が入っています。",
            f"取り込み画面の「見出しの行」に {header_row + 1} を指定するか、"
            "上の行を削除してください。"))

    if info["total_rows"]:
        issues.append(_issue(
            "中", f"合計・小計らしい行が {len(info['total_rows'])} 行あります。"
                  "そのまま取り込むと二重に数えられます。",
            "合計行を削除してから取り込んでください（集計はアプリ側でできます）。"))

    if info["empty_names"]:
        issues.append(_issue(
            "中", f"列名が空の列が {len(info['empty_names'])} 個あります。",
            "列名を付けてください（空のままだと自動で仮の名前が付きます）。"))

    if info["dup_names"]:
        issues.append(_issue(
            "中", f"同じ列名が複数あります: {'、'.join(info['dup_names'][:5])}",
            "区別できる名前に変えてください（取り込み時は連番が付きます）。"))

    if info["ragged"]:
        issues.append(_issue(
            "中", f"見出しより列が多い行が {info['ragged']} 行あります。"
                  "区切り文字がデータの中に入っている可能性があります。",
            "その列を引用符で囲むか、区切り文字を変えて出し直してください。"))

    # --- 気に留めておく程度 --------------------------------------------------
    for name, odd in info["mixed"][:3]:
        issues.append(_issue(
            "低", f"「{name}」は数字の列に見えますが、文字が混ざっています"
                  f"（{'、'.join(odd)}）。",
            "空欄や「-」「N/A」は空にしておくと、数値として取り込めます。"))
    if info["empty_cols"]:
        issues.append(_issue(
            "低", f"中身が空の列があります: {'、'.join(info['empty_cols'][:5])}",
            "取り込む列の選択から外せます。"))
    if info["blank_rows"]:
        issues.append(_issue(
            "低", f"途中に空行が {info['blank_rows']} 行あります。", "空行は取り込み時に残ります。"))
    if info["multiline"]:
        issues.append(_issue(
            "低", "セルの中で改行しているところがあります。",
            "表示は崩れませんが、検索や集計がしにくくなります。"))
    if merged is None:
        issues.append(_issue(
            "低", "ファイルが大きいため、セル結合までは調べていません。", ""))

    levels = {i["level"] for i in issues}
    out["issues"] = issues
    out["verdict"] = ("取り込みに向かない" if "高" in levels else
                      "手直しが要る" if "中" in levels else
                      "そのまま取り込める")
    return out


def summary_line(res: dict) -> str:
    """一覧に出す一言。"""
    high = [i for i in res["issues"] if i["level"] == "高"]
    if res["verdict"] == "そのまま取り込める":
        return "そのまま取り込める"
    if high:
        return f"{res['verdict']}（{high[0]['text'][:40]}）"
    mid = [i for i in res["issues"] if i["level"] == "中"]
    return f"{res['verdict']}（{mid[0]['text'][:40]}）" if mid else res["verdict"]


# ==========================================================================
# ===== 元 chats.py
# ユーザーごとのチャット履歴。
#
#   data/users/<ユーザー>/chats/index.json … 一覧（タイトルと日時だけ）
#   data/users/<ユーザー>/chats/<ID>.json  … 会話の中身
#
# 会話1件に保存するのは次の2つ。
#
#   messages    … LLMに送るメッセージ列。これが無いと「続きから」会話できない
#   render_log  … 画面に描くアイテム（テキスト・SQL・表・グラフ・作成ファイル）
#
# 一覧を別ファイルにしているのは、サイドバーを描くたびに全会話を読み込まないため。
# index.json が壊れた/消えた場合は、置いてある会話ファイルから作り直す。
#
# 古い会話は2つの条件で自動的に消える。
#   本数   … CHAT_HISTORY_LIMIT を超えたぶん（古い順）
#   保存期間 … 最後に使った日から CHAT_HISTORY_DAYS を過ぎたもの（既定90日）
# 掃除は一覧を読むついでに行う。常駐の掃除役を置かずに済ませるため。
#
# Excel等の作成ファイルはバイト列なのでJSONに入らない。上限までは base64 で埋め込み、
# 超えるものは本体を捨てる（過去の会話を開いても再ダウンロードはできない）。
# ==========================================================================
import base64
import json
import re
import threading
import uuid
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

import config

_INDEX_NAME = "index.json"
_ID_RE = re.compile(r"[^0-9a-zA-Z_-]")
_TITLE_MAX = 40


# --- 場所 ---------------------------------------------------------------------

def chats_dir(user) -> Path:
    key = getattr(user, "safe_key", None) or str(user)
    return config.USER_META_DIR / key / "chats"


def _safe_id(chat_id: str) -> str:
    """ファイル名に使う前に無害化する（.. や / を混ぜられないように）。"""
    return _ID_RE.sub("", str(chat_id))[:64]


def _chat_file(user, chat_id: str) -> Path:
    return chats_dir(user) / f"{_safe_id(chat_id)}.json"


def new_id() -> str:
    # 先頭に日時を置いて、ファイル名を見ただけで新しい順に並ぶようにする
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def now() -> str:
    """表示物に打つ時刻。会話を積む側（chat_bp）から使う。"""
    return _now()


# --- ファイル入出力 -------------------------------------------------------------

def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[chats] 読めませんでした: {p} ({e})")
        return None


def _write_json(p: Path, data) -> None:
    """一時ファイルに書いてから差し替える。

    直接上書きすると、書いている途中で落ちた（停電・強制終了・ディスク満杯）とき
    ファイルが途中まででしか残らず、次に読んだ側が「空」と見なして上書きしてしまう。
    """
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, default=str), encoding="utf-8")
    # 置き換えは、読み取り中の別スレッドに当たると Windows で失敗するので少し待って数回やり直す
    config.replace_atomic(tmp, p)


#: 会話一覧（index.json）の「読む → 足す → 書き戻す」を直列にする。会話ごとの鍵では
#: 別々の会話（質問の途中でロボットを実行、など）の同時保存を防げず、後勝ちで一覧から消える
_index_lock = threading.RLock()


#: 会話1つにつき1本の鍵。「読む → 足す → まるごと書き戻す」を直列にするため。
#: 鍵が無いと、同じ会話への送信が重なったとき、後から終わった方が
#: 先に終わった方のやり取りを消してしまう（丸ごと上書きするので）。
_chat_locks: dict = {}
_chat_locks_guard = threading.Lock()


def lock_for(user, chat_id: str):
    """その会話の鍵を返す（同じ会話なら毎回同じもの）。

    同じスレッドが二重に取ることがある（load → persist）ので RLock。
    """
    key = f"{getattr(user, 'safe_key', None) or str(user)}/{_safe_id(chat_id)}"
    with _chat_locks_guard:
        lk = _chat_locks.get(key)
        if lk is None:
            lk = _chat_locks[key] = threading.RLock()
        return lk


# --- 一覧 ---------------------------------------------------------------------

def _index_path(user) -> Path:
    return chats_dir(user) / _INDEX_NAME


def _rebuild_index(user) -> list[dict]:
    """会話ファイルから一覧を作り直す（index.json を失った場合の保険）。"""
    items = []
    for p in chats_dir(user).glob("*.json"):
        if p.name == _INDEX_NAME:
            continue
        data = _read_json(p)
        if not isinstance(data, dict) or not data.get("id"):
            continue
        items.append(_summary(data))
    items.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
    items = _drop_expired(user, items)
    if items:
        _write_json(_index_path(user), {"chats": items})
    return items


def _expired(summary: dict) -> bool:
    """保存期間を過ぎた会話か。

    数えるのは「最後に使った日」から。開いて続きを話した会話は寿命が延びる。
    日付が読めないものは、消して困る方が大きいので残す。
    """
    if config.CHAT_HISTORY_DAYS <= 0:
        return False
    stamp = summary.get("updated_at") or summary.get("created_at") or ""
    try:
        used = datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    return (datetime.now() - used).days > config.CHAT_HISTORY_DAYS


def is_robot_run(summary: dict) -> bool:
    """マイロボットの実行結果の会話か。

    実行のときに付ける印（robot＝ロボットの id）で見る。印を付ける前（2026-12-16 より前）の
    実行結果は、題の先頭の 🤖 で見分ける（実行結果の題は必ず「🤖 名前 月/日 時:分」）。
    """
    return bool(summary.get("robot")) or str(summary.get("title") or "").startswith("🤖")


def _kept_for_robots(user) -> set | None:
    """マイロボットの元になった会話の id。ロボットが登録されている間は、自動では消さない。

    カードの「元の会話」から開いて、どういうやり取りで作ったロボットかを確かめるため。
    robots.json が読めないときは None（どれが元の会話か分からない）。呼ぶ側はそのとき何も消さない
    （消した会話は戻せない。読めるようになれば、次の回にいつもどおり片付く）。
    """
    try:
        items, broken = _robots_read(user)
    except Exception as e:
        print(f"[chats] マイロボットの一覧を読めませんでした（会話の自動削除を見送ります）: {e}")
        return None
    if broken:
        print(f"[chats] マイロボットの一覧が壊れています（会話の自動削除を見送ります・{_key_label(user)}）")
        return None
    return {str(r.get("from_chat")) for r in items if r.get("from_chat")}


def _drop_expired(user, items: list[dict]) -> list[dict]:
    """期限切れの会話を実体ごと消して、残ったぶんを返す。マイロボットの元になった会話は消さない。"""
    if not any(_expired(c) for c in items):
        return list(items)                 # ふだんはここで帰る（ロボットの一覧を読まない）
    kept_ids = _kept_for_robots(user)
    if kept_ids is None:
        return list(items)
    keep, gone = [], 0
    for c in items:
        if _expired(c) and c.get("id") not in kept_ids:
            f = _chat_file(user, c.get("id", ""))
            if f.exists():
                f.unlink()
            gone += 1
        else:
            keep.append(c)
    if gone:
        print(f"[chats] 保存期間({config.CHAT_HISTORY_DAYS}日)を過ぎた会話を"
              f"{gone}件削除しました（{_key_label(user)}）")
    return keep


def _key_label(user) -> str:
    return getattr(user, "username", None) or str(user)


def list_chats(user) -> list[dict]:
    """会話の一覧（新しい順）。中身は読まない。"""
    if user is None or not chats_dir(user).exists():
        return []
    data = _read_json(_index_path(user)) if _index_path(user).exists() else None
    items = data.get("chats") if isinstance(data, dict) else data
    if not isinstance(items, list):
        items = None
    if not items:
        return _rebuild_index(user)
    # 実体が消えているものは一覧からも落とす
    items = [c for c in items
             if isinstance(c, dict) and c.get("id") and _chat_file(user, c["id"]).exists()]
    items.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
    # 期限切れは、一覧を出すついでに片付ける（掃除専用の仕組みを持たない）。
    # 読み直してから書くまでを鍵の中でやる。外でやると、この間に始まった新しい
    # 会話が古い一覧で上書きされ、サイドバーから消える
    with _index_lock:
        kept = _drop_expired(user, items)
        if len(kept) != len(items):
            fresh = _read_json(_index_path(user)) if _index_path(user).exists() else None
            cur = fresh.get("chats") if isinstance(fresh, dict) else fresh
            if isinstance(cur, list):
                # 待っている間に増えた会話は残す（消すのは期限切れだけ）
                gone = {c.get("id") for c in items} - {c.get("id") for c in kept}
                kept = [c for c in cur
                        if isinstance(c, dict) and c.get("id") and c.get("id") not in gone
                        and _chat_file(user, c["id"]).exists()]
                kept.sort(key=lambda c: c.get("updated_at") or "", reverse=True)
            _save_index(user, kept)
    return kept


def _summary(chat: dict) -> dict:
    out = {
        "id": chat.get("id"),
        "title": chat.get("title") or "（無題）",
        "created_at": chat.get("created_at") or "",
        "updated_at": chat.get("updated_at") or "",
        "db_names": list(chat.get("db_names") or []),
        "n_turns": sum(1 for m in (chat.get("messages") or []) if m.get("role") == "user"),
    }
    if chat.get("robot"):
        out["robot"] = str(chat["robot"])      # マイロボットの実行結果（どのロボットの結果か）
    return out


def _trim_to_limit(user, items: list[dict]) -> list[dict]:
    """上限を超えた古い会話を実体ごと消して、残ったぶんを返す（items は新しい順）。

    ふつうの会話と、マイロボットの実行結果の会話は別々に数える（それぞれ CHAT_HISTORY_LIMIT 件まで）。
    いっしょに数えると、定期実行のロボットが1つあるだけで結果の会話が上限を使い切り、
    ふつうの会話が押し出されて消える（6時間ごとなら約25日で100件）。
    マイロボットの元になった会話は数に入れず、消さない（_kept_for_robots）。
    """
    kept_ids = _kept_for_robots(user)
    if kept_ids is None:
        return items
    counts = {True: 0, False: 0}
    out = []
    for c in items:
        if c.get("id") in kept_ids:
            out.append(c)
            continue
        kind = is_robot_run(c)
        counts[kind] += 1
        if counts[kind] <= config.CHAT_HISTORY_LIMIT:
            out.append(c)
            continue
        f = _chat_file(user, c.get("id", ""))
        if f.exists():
            f.unlink()
    return out


def _save_index(user, items: list[dict]) -> None:
    _write_json(_index_path(user), {"chats": items})


def _upsert_index(user, summary: dict) -> list[dict]:
    with _index_lock:
        items = [c for c in list_chats(user) if c.get("id") != summary["id"]]
        items.insert(0, summary)
        items.sort(key=lambda c: c.get("updated_at") or "", reverse=True)

        # 上限を超えた古い会話は実体ごと削除（ふつうの会話と、ロボットの実行結果は別々に数える）
        if len(items) > config.CHAT_HISTORY_LIMIT:
            items = _trim_to_limit(user, items)
        _save_index(user, items)
        return items


# --- 作成ファイル(bytes)の出し入れ ------------------------------------------------

def _encode_item(item: dict) -> dict:
    out = dict(item)
    # 表示物1つずつに時刻を持たせる。会話の created_at だけでは
    # 「その日に始めた」までしか分からず、いつ何を聞いたのかを追えない。
    # 質問には積んだ時刻が入っているので、ここで入るのは応答側の完了時刻になる。
    # 差を取れば、その質問にどれだけ待たされたかも分かる。
    out.setdefault("at", _now())
    data = out.get("data")
    if isinstance(data, (bytes, bytearray)):
        if len(data) <= config.CHAT_EMBED_FILE_MAX_BYTES:
            out["data"] = base64.b64encode(bytes(data)).decode("ascii")
            out["_b64"] = True
        else:                              # 大きすぎるので中身は保存しない
            out.pop("data", None)
            out["_no_data"] = True
    return out


def _decode_item(item: dict) -> dict:
    out = dict(item)
    if out.pop("_b64", False):
        try:
            out["data"] = base64.b64decode(out.get("data") or "")
        except Exception:
            out.pop("data", None)
            out["_no_data"] = True
    return out


# --- 読み書き -------------------------------------------------------------------

def make_title(messages: list[dict]) -> str:
    """最初のユーザー発言をタイトルにする。"""
    for m in messages or []:
        if m.get("role") != "user" or not m.get("content"):
            continue
        content = m["content"]
        if isinstance(content, list):
            # 画像つきの発言は content が配列。文字の部分だけ拾う。
            content = "".join(p.get("text", "") for p in content
                              if isinstance(p, dict) and p.get("type") == "text")
        t = " ".join(str(content).split())
        if t:
            return t[:_TITLE_MAX] + ("…" if len(t) > _TITLE_MAX else "")
    return "（無題）"


def heal_messages(messages: list) -> list:
    """結果の付いていない tool_calls を履歴から落とす。

    配信の途中で切断されると、「AIがツールを呼ぼうとした」という記録だけが
    残り、対応する {"role": "tool"} が無い履歴になる。OpenAI互換APIは
    これを 400 で拒むので、その会話は以後ずっと使えなくなる。

    落とすのは呼び出しの記録だけ。利用者の発言と、実行が終わっている
    ツール結果はそのまま残す。
    """
    if not messages:
        return messages
    answered = {str(m.get("tool_call_id")) for m in messages
                if isinstance(m, dict) and m.get("role") == "tool"}
    out, drop_ids = [], set()
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        calls = m.get("tool_calls") or []
        if m.get("role") == "assistant" and calls:
            ids = {str(c.get("id")) for c in calls if isinstance(c, dict)}
            if ids - answered:                 # 1つでも結果が無ければ丸ごと落とす
                drop_ids |= ids
                # 本文だけ書いていたなら、それは残す価値がある
                if (m.get("content") or "").strip():
                    out.append({"role": "assistant", "content": m["content"]})
                continue
        if m.get("role") == "tool" and str(m.get("tool_call_id")) in drop_ids:
            continue                           # 落とした呼び出しの結果も外す
        out.append(m)
    return out


#: 削除された会話のID（利用者ごと）。回答を流している最中に削除されると、
#: 流し終えた側が手元の内容を書き戻して復活してしまうので、ここで断つ。
#: プロセスの中だけで持つ（削除も書き戻しも同じプロセスで起きる）。
_deleted_chats: "OrderedDict[str, bool]" = OrderedDict()
_DELETED_MAX = 500


def _deleted_key(user, chat_id: str) -> str:
    return f"{getattr(user, 'safe_key', None) or str(user)}/{_safe_id(chat_id)}"


def mark_deleted(user, chat_id: str) -> None:
    """この会話は消えたことにする（以後の書き戻しを受け付けない）。"""
    _deleted_chats[_deleted_key(user, chat_id)] = True
    while len(_deleted_chats) > _DELETED_MAX:
        _deleted_chats.popitem(last=False)


def is_deleted(user, chat_id: str) -> bool:
    return _deleted_key(user, chat_id) in _deleted_chats


def save_chat(user, chat_id: str, messages: list[dict], render_log: list[dict],
              db_names=None, tables=None, title: str = "", created_at: str = "",
              table_names=None, robot: str = "") -> dict:
    """会話を保存し、一覧用の要約を返す。

    robot … マイロボットの実行結果の会話なら、そのロボットの id（履歴で見分けるための印）。
    """
    if is_deleted(user, chat_id):
        # 回答の途中で削除された会話。書き戻すと画面上で復活してしまう
        print(f"[chats] 削除済みの会話 {chat_id} は保存しません。")
        return {"id": chat_id, "deleted": True}
    chat = {
        "id": chat_id,
        "title": title or make_title(messages),
        "created_at": created_at or _now(),
        "updated_at": _now(),
        "db_names": list(db_names or []),
        # 実際にSQLが触った表（"DBファイル名.テーブル名"）。表ルーターの控え
        "table_names": list(table_names or []),
        "tables": dict(tables or {}),
        # system prompt は開くたびに作り直すので保存しない（カタログ変更に追従させる）
        # 途中で切れた tool_calls はここで落とす（残すと次から必ず400になる）
        "messages": heal_messages(
            [m for m in (messages or []) if m.get("role") != "system"]),
        "render_log": [_encode_item(i) for i in (render_log or [])],
    }
    if robot:
        chat["robot"] = str(robot)
    _write_json(_chat_file(user, chat_id), chat)
    summary = _summary(chat)
    _upsert_index(user, summary)
    return summary


def load_chat(user, chat_id: str) -> dict | None:
    p = _chat_file(user, chat_id)
    if not p.exists():
        return None
    data = _read_json(p)
    if not isinstance(data, dict):
        return None
    data["render_log"] = [_decode_item(i) for i in (data.get("render_log") or [])]
    # 既に壊れて保存されている会話も、開いた時点で直す
    data["messages"] = heal_messages(data.get("messages") or [])
    return data


def delete_chat(user, chat_id: str) -> bool:
    p = _chat_file(user, chat_id)
    existed = p.exists()
    # 先に印を付ける。回答を流している最中でも、その処理の書き戻しを断つため
    mark_deleted(user, chat_id)
    if existed:
        p.unlink()
    with _index_lock:
        _save_index(user, [c for c in list_chats(user) if c.get("id") != chat_id])
    return existed


def label(summary: dict) -> str:
    """サイドバーのプルダウンに出す1行。"""
    stamp = (summary.get("updated_at") or "")[5:16].replace("T", " ")   # MM-DD HH:MM
    title = summary.get("title") or "（無題）"
    return f"{title}　（{stamp}）" if stamp else title


# ==========================================================================
# ===== 元 history.py
# 取り込みの更新履歴。
#
# ジョブ定義（import_jobs.yaml）が持っているのは直前1回ぶんの結果だけなので、
# 「先週の火曜は何行入ったのか」「いつから失敗し続けているのか」を追えない。
# そこで、1回の取り込みにつき1件をここに追記していく。
#
# 置き場所は data/import_history.jsonl（1行1件のJSON）。
# YAML ではなく追記型にしているのは、実行のたびに全件を書き直したくないため。
# 手動の取り込みも定期取り込みも同じ形で残し、kind で区別する。
# ==========================================================================
import json
import threading
from datetime import datetime
from pathlib import Path

import config

_history_lock = threading.Lock()
# 追記のたびに全件を数え直さないよう、行数はプロセス内で覚えておく。
# 別プロセス（cron の python core.py refresh など）が書くとずれるが、間引きは後追いで効けばよい。
_count: int | None = None

IMPORT_RECORD_KINDS = {"manual": "手動", "auto": "定期", "job": "定期（手動実行）",
                       "realtime": "リアルタイム"}


def _history_path() -> Path:
    return config.IMPORT_HISTORY_FILE


def add_import_record(db_file: str, table: str, ok: bool, message: str, *,
        kind: str = "manual", mode: str = "replace", rows: int = 0,
        removed: int = 0, kept=None, keep=None, source: str = "",
        sheet: str | None = None, job_id: str | None = None,
        job_name: str | None = None, user: str | None = None,
        started: datetime | None = None) -> dict:
    """1回ぶんの結果を残す。記録に失敗しても取り込み自体は止めない。"""
    now = datetime.now()
    rec = {
        "at": (started or now).isoformat(timespec="seconds"),
        "db_file": db_file, "table": table,
        "ok": bool(ok), "kind": kind, "mode": mode,
        "rows": int(rows or 0), "removed": int(removed or 0),
        "kept": kept, "keep": keep,
        "source": str(source or ""), "sheet": sheet,
        "job_id": job_id, "job_name": job_name, "user": user,
        "message": message,
        "seconds": round((now - started).total_seconds(), 1) if started else None,
    }
    global _count
    try:
        with _history_lock:
            p = _history_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            if _count is None:
                _count = _line_count(p)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            _count += 1
            _trim_if_needed(p)
    except Exception as e:                       # 履歴が書けなくても取り込みは成功扱い
        print(f"[history] 記録できませんでした: {e}")
    return rec


def _line_count(p: Path) -> int:
    if not p.exists():
        return 0
    with p.open("rb") as f:
        return sum(1 for line in f if line.strip())


def _trim_if_needed(p: Path) -> None:
    """行数が上限を超えたら、新しい方から上限ぶんだけ残す。

    毎回書き直すと重いので、1割ぶん超えてからまとめて間引く。
    """
    global _count
    limit = max(1, config.IMPORT_HISTORY_MAX)
    if (_count or 0) <= limit * 1.1:
        return
    lines = [x for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    keep = lines[-limit:]
    config.write_text_atomic(p, "\n".join(keep) + "\n")
    _count = len(keep)


def _read_all() -> list[dict]:
    p = _history_path()
    if not p.exists():
        return []
    out = []
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue                          # 壊れた行は飛ばす
            if isinstance(rec, dict):
                out.append(rec)
    except Exception as e:
        print(f"[history] 読めませんでした: {p} ({e})")
    return out


def _newest_first(items: list[dict]) -> list[dict]:
    """新しい順に並べる。

    at は秒までしか持たないので、同じ秒の中は「後に書いた方が新しい」で決める。
    先に並びを逆にしてから安定ソートすると、同着がその順で残る。
    """
    items = list(reversed(items))
    items.sort(key=lambda r: r.get("at") or "", reverse=True)
    return items


def for_table(db_file: str, table: str, limit: int = 30) -> list[dict]:
    """あるテーブルの履歴を新しい順で。"""
    hit = _newest_first([r for r in _read_all()
                         if r.get("db_file") == db_file and r.get("table") == table])
    return hit[:limit] if limit else hit


def recent_import_records(limit: int = 100) -> list[dict]:
    """テーブルを問わず、新しい順に。取り込み全体の傾向を見るとき用。"""
    hit = _newest_first(_read_all())
    return hit[:limit] if limit else hit


def counts() -> dict[tuple, int]:
    """(DB, テーブル) ごとの件数。"""
    out: dict[tuple, int] = {}
    for r in _read_all():
        key = (r.get("db_file"), r.get("table"))
        out[key] = out.get(key, 0) + 1
    return out


def latest_by_source() -> dict[str, dict]:
    """取り込み元ファイルごとの、いちばん新しい記録。

    「このファイルはもう取り込んだのか」「いつ・どのテーブルに入ったのか」を
    ファイルの一覧と突き合わせるために使う。キーはファイルパス。
    """
    out: dict[str, dict] = {}
    for r in _newest_first(_read_all()):
        src = str(r.get("source") or "")
        if src and src not in out:
            out[src] = r
    return out


def _rewrite_history(p: Path, lines: list) -> None:
    """更新履歴を書き直す（行数の控えも作り直させる）。"""
    global _count
    text = "".join(line + "\n" for line in lines)
    config.write_text_atomic(p, text)
    _count = None


def rename_table_in_history(db_file: str, old: str, new: str) -> int:
    """表の改名にあわせて、更新履歴のテーブル名も付け替える。戻り値は件数。

    付け替えないと、その表の「更新履歴」タブが新しい名前では空になり、
    いつ・どのファイルから入ったのかが辿れなくなる。
    """
    with _history_lock:
        p = _history_path()
        if not p.exists():
            return 0
        out, hit = [], 0
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                out.append(line)              # 読めない行はそのまま残す
                continue
            if (isinstance(rec, dict) and rec.get("db_file") == db_file
                    and rec.get("table") == old):
                rec["table"] = new
                hit += 1
                line = json.dumps(rec, ensure_ascii=False)
            out.append(line)
        if hit:
            _rewrite_history(p, out)
        return hit


def drop_table_from_history(db_file: str, table: str) -> int:
    """消した表の更新履歴を落とす。戻り値は件数。

    残すと、消した表が「更新履歴」にだけ生き残り、取り込み元ファイルの一覧でも
    「このファイルはもう取り込み済み」と出てしまう（取り込み直せない）。
    """
    with _history_lock:
        p = _history_path()
        if not p.exists():
            return 0
        out, hit = [], 0
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                out.append(line)
                continue
            if (isinstance(rec, dict) and rec.get("db_file") == db_file
                    and rec.get("table") == table):
                hit += 1
                continue
            out.append(line)
        if hit:
            _rewrite_history(p, out)
        return hit


# ==========================================================================
# ===== 元 catalog_history.py
# 用語集・例文の変更履歴。誰が・いつ・何を・どう変えたかを残す。
#
# カタログは全員共通の土台で、チャットからは一般ユーザーも書けるようにした。
# 書けるようにした以上、「いつの間にか定義が変わっていた」が起きるので、
# 変更のたびに1件を追記して、後から辿れるようにする。
#
# 置き場所は data/catalog_history.jsonl（1行1件のJSON・追記型）。
# import_history と同じ考え方で、YAMLに混ぜない（メタ情報は「現在の定義」だけを
# 持ち、履歴で膨らませない。normalize が知らないキーを消す作りとも衝突しない）。
# ==========================================================================
import json
import threading
from datetime import datetime
from pathlib import Path

import config

_catalog_history_lock = threading.Lock()

#: 表示用のラベル
OPS = {"add": "新規", "update": "変更", "remove": "削除", "lock": "ロック", "unlock": "ロック解除"}


def _catalog_history_path() -> Path:
    return config.CATALOG_HISTORY_FILE


def add_catalog_change(kind: str, op: str, db_file: str, name: str, *,
        user: str | None = None, table: str | None = None,
        before=None, after=None, source: str = "chat") -> None:
    """1件追記する。失敗しても本体の保存は止めない（履歴は本体より弱い）。"""
    rec = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "kind": kind, "op": op, "db": db_file, "table": table or "",
        "name": name, "user": user or "不明", "source": source,
        "before": before, "after": after,
    }
    try:
        with _catalog_history_lock:
            p = _catalog_history_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            _trim(p)
    except Exception as e:
        print(f"[catalog_history] 書けませんでした: {e}")


_trim_calls = [0]


def _trim(p: Path) -> None:
    """上限を超えたら古い行から捨てる（毎回数えず、たまに間引く）。

    数えるには全行を読むので、追記 50 回に 1 回だけ数える（用語集の一括保存は用語ごとに1行書くため、
    毎回読むと保存1回で何十回も全ファイルを読むことになる）。鍵の中で呼ばれる。
    """
    _trim_calls[0] += 1
    if _trim_calls[0] % 50:
        return
    lines = p.read_text(encoding="utf-8").splitlines()
    if len(lines) > config.CATALOG_HISTORY_MAX * 1.2:
        keep = lines[-config.CATALOG_HISTORY_MAX:]
        config.write_text_atomic(p, "\n".join(keep) + "\n")


def read_changes(db_file: str = "", kind: str = "", *, name: str | None = None,
                 table: str | None = None, sql: str | None = None,
                 limit: int = 200) -> list[dict]:
    """履歴を新しい順に返す。壊れた行は飛ばす。

    name（用語名・例文の質問文）と table（置き場所。"" は全体）で1件ぶんの版の並びに絞る。
    例文は質問文が変わっても同じ例文を辿れるよう、sql（空白・大文字小文字を無視して比べる）でも拾う。
    どれも無ければ、その種類の最近の変更をそのまま返す。カタログ画面の「履歴」「最近の変更」が読む。
    """
    p = _catalog_history_path()
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    key_sql = _norm_sql(sql) if sql else None
    out: list[dict] = []
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        if db_file and str(rec.get("db") or "") != db_file:
            continue
        if kind and str(rec.get("kind") or "") != kind:
            continue
        if table is not None and str(rec.get("table") or "") != str(table or ""):
            continue
        if name is not None or key_sql:
            hit = name is not None and str(rec.get("name") or "") == name
            if not hit and key_sql:
                for side in (rec.get("before"), rec.get("after")):
                    if isinstance(side, dict) and _norm_sql(str(side.get("sql") or "")) == key_sql:
                        hit = True
                        break
            if not hit:
                continue
        out.append(rec)
        if len(out) >= limit:
            break
    return out


# ==========================================================================
# ===== 元 prefs.py
# ログインユーザーごとの画面の状態。
#
#   data/users/<ユーザー>/prefs.yaml
#
# 覚えておくのは次の2つ。
#
#   selection … 対象データの選択（{DBファイル名: [テーブル名, ...]}）
#   model     … 使うモデル
#
# セッション（Cookie）に置くとログアウトやブラウザを閉じたときに消えてしまう。
# 毎回選び直すのは手間なので、そのユーザーのフォルダにファイルとして残す。
# カタログやチャット履歴と同じ場所に置くので、退職者のデータを消すときは
# そのユーザーのフォルダごと消せばよい。
# ==========================================================================
import threading

import yaml

import config

#: 好み（prefs.yaml）の「読む → 直す → 丸ごと書き戻す」を直列にする鍵。
#: 読むところまで鍵に入れないと、別々の項目（モデルと対象外の表）を同時に保存したとき
#: 後から書いた方が、先に書かれた項目を消してしまう。入れ子で取れるよう RLock。
_prefs_lock = threading.RLock()

# ここに挙げたキーだけを読み書きする（余計なものが混ざっても無視する）
# rag_off      … 検索対象から外したナレッジベースのid（外したものを持つ理由は
#                 rag_excluded_ids のコメントを参照）
# rag_settings … 検索の効き方（rag/settings.py の RAG_SPECS）
# tables_off   … 分析の対象から外したテーブル名（外したものを持つ理由は
#                 rag_off と同じ。新しく取り込んだ表は既定で対象に入る）
# memory_off   … パーソナライズ（会話から自動で覚える）を止めているか
KEYS = ("model", "rag_off", "rag_settings", "tables_off", "memory_off")


def _key(user) -> str:
    """保存先のフォルダ名。catalog / chats と同じ決め方にする。"""
    return getattr(user, "safe_key", None) or str(user)


def _prefs_path(user):
    return config.USER_META_DIR / _key(user) / "prefs.yaml"


def load(user) -> dict:
    if user is None:
        return {}
    p = _prefs_path(user)
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[prefs] 読めませんでした: {p} ({e})")
        return {}
    return {k: v for k, v in data.items() if k in KEYS} if isinstance(data, dict) else {}


def _save(user, data: dict) -> None:
    p = _prefs_path(user)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _prefs_lock:
        config.write_text_atomic(p, yaml.safe_dump({k: data[k] for k in KEYS if k in data},
                                                   allow_unicode=True, sort_keys=False))


def set_value(user, key: str, value) -> None:
    """1項目だけ更新する。他の項目は触らない。

    読む → 直す → 書くを鍵の中でまとめて行う（別の項目を同時に保存しても消えない）。
    """
    if user is None or key not in KEYS:
        return
    with _prefs_lock:
        data = load(user)
        data[key] = value
        _save(user, data)


def rename_in_tables_off(old: str, new: str) -> int:
    """全利用者の「対象から外した表」の名前を付け替える（表の改名の後始末）。

    利用者本人の保存と重なっても消えないよう、prefs と同じ鍵の中で読み書きする
    （生の prefs.yaml を直接書き換えると、その保存を取りこぼす）。
    """
    root = config.USER_META_DIR
    if not root.exists():
        return 0
    hit = 0
    with _prefs_lock:
        for pf in sorted(root.glob("*/prefs.yaml")):
            who = pf.parent.name                  # load/_save はフォルダ名の文字列でも引ける
            data = load(who)
            off = data.get("tables_off")
            if isinstance(off, list) and old in off:
                data["tables_off"] = [new if t == old else t for t in off]
                _save(who, data)
                hit += 1
    return hit


def drop_from_tables_off(name: str) -> int:
    """消えた表を、全利用者の「対象から外した表」から取り除く（表の削除の後始末）。

    残すと、同じ名前で取り込み直したときに、その人だけ最初から対象外になってしまう。
    """
    root = config.USER_META_DIR
    if not root.exists():
        return 0
    hit = 0
    with _prefs_lock:
        for pf in sorted(root.glob("*/prefs.yaml")):
            who = pf.parent.name
            data = load(who)
            off = data.get("tables_off")
            if isinstance(off, list) and name in off:
                data["tables_off"] = [t for t in off if t != name]
                _save(who, data)
                hit += 1
    return hit


# ==========================================================================
# ===== パーソナライズ（利用者について、会話から自動で覚える）
#
#   data/users/<ユーザー>/memory.yaml
#     text:       本文（1つのテキスト。箇条書きの行の集まり）
#     updated_at: 最後に変わった時刻（画面が「変わったか」を見るための印）
#
# ChatGPT のメモリと同じ発想。回答のあとにもう1回AIを呼び、直近のやり取りを踏まえて
# 本文を書き直させる（足す・直す・消す）。次の質問からシステムプロンプトの「この利用者について」に載る。
# 本人は「パーソナライズ」の画面（サイドバーのマイロボットの下）で本文をそのまま編集できる。
# データの中身や1回きりの指示は覚えない（brain.extract_memory の決まり）。本人だけのもの。
# ==========================================================================
_memory_lock = threading.RLock()
#: 管理者の決めごとのファイル（パーソナライズ・マイロボット・出力先・取り込み元フォルダ）を
#: 「読む→直す→丸ごと書き戻す」ときの鍵。1本で足りる（管理者の保存はめったに重ならないし、
#: 重なったときに片方の変更が黙って消えるのを防ぐのが目的）。利用者ごとの memory.yaml 用の
#: _memory_lock とは別物。
_settings_file_lock = threading.RLock()
MEMORY_SETTING_RANGES = {"max_chars": (100, 20000)}


def _memory_setting_defaults() -> dict:
    return {"enabled": bool(config.MEMORY_ENABLED), "model": str(config.MEMORY_MODEL or ""),
            "max_chars": int(config.MEMORY_MAX_CHARS)}


def memory_settings() -> dict:
    """パーソナライズの決めごと。管理者が画面で保存した値 > env（config）。範囲の外は寄せる。"""
    out = _memory_setting_defaults()
    p = config.MEMORY_SETTINGS_FILE
    if p.exists():
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"[memory] 決めごとの設定を読めませんでした: {p} ({e})")
            data = {}
        if isinstance(data, dict):
            if "enabled" in data:
                out["enabled"] = bool(data["enabled"])
            if "model" in data:
                out["model"] = str(data.get("model") or "").strip()
            if "max_chars" in data:
                try:
                    out["max_chars"] = int(data["max_chars"])
                except (TypeError, ValueError):
                    pass
    lo, hi = MEMORY_SETTING_RANGES["max_chars"]
    out["max_chars"] = max(lo, min(int(out["max_chars"]), hi))
    return out


def memory_settings_note() -> dict:
    p = config.MEMORY_SETTINGS_FILE
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    return ({"updated_by": str(data.get("updated_by") or ""), "updated_at": str(data.get("updated_at") or "")}
            if isinstance(data, dict) else {})


def save_memory_settings(values: dict, user: str | None = None) -> dict:
    """管理者が決めた値を保存する。範囲の外・知らないモデルは ValueError（保存しない）。"""
    with _settings_file_lock:           # 読む→直す→書くを1本にする
        return _save_memory_settings_locked(values, user)


def _save_memory_settings_locked(values: dict, user: str | None = None) -> dict:
    cur = memory_settings()
    if "enabled" in values:
        if not isinstance(values["enabled"], bool):
            raise ValueError("「パーソナライズを使う」は true / false で指定してください。")
        cur["enabled"] = values["enabled"]
    if "model" in values:
        model = str(values.get("model") or "").strip()
        known = list(models.available())
        if model and known and model not in known:
            raise ValueError("そのモデルは「モデル設定」で使えるモデルに入っていません。")
        cur["model"] = model
    if "max_chars" in values:
        try:
            v = int(str(values["max_chars"]).strip())
        except (TypeError, ValueError):
            raise ValueError("「本文の上限（文字）」は数で入力してください。")
        lo, hi = MEMORY_SETTING_RANGES["max_chars"]
        if not (lo <= v <= hi):
            raise ValueError(f"「本文の上限（文字）」は {lo}〜{hi} の範囲で入力してください。")
        cur["max_chars"] = v
    p = config.MEMORY_SETTINGS_FILE
    config.write_text_atomic(p, yaml.safe_dump({**cur, "updated_by": user or "", "updated_at": chats.now()},
                                               allow_unicode=True, sort_keys=False))
    return memory_settings()


# --- 画面の決めごと（会話の中の枠を畳むか。管理者メニューのタブ） ------------------------
# 作りはパーソナライズの決めごとと同じ: 管理者が画面で保存した値 > env（config）。
# 中身は3つの on/off だけなので、範囲の表は無い。

#: 設定の名前と、画面に出す言い方。ここに無いキーは受け取らない。
CHAT_DISPLAY_KEYS = {"fold_sql": "SQLの枠", "fold_sources": "社内文書の検索",
                     "fold_proposals": "登録の提案カード"}


def _chat_display_defaults() -> dict:
    return {"fold_sql": bool(config.CHAT_FOLD_SQL),
            "fold_sources": bool(config.CHAT_FOLD_SOURCES),
            "fold_proposals": bool(config.CHAT_FOLD_PROPOSALS)}


def _chat_display_file() -> dict:
    p = config.CHAT_DISPLAY_FILE
    with _chat_display_lock:
        if not p.exists():
            return {}
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"[display] 画面の決めごとを読めませんでした: {p} ({e})")
            return {}
    return data if isinstance(data, dict) else {}


def chat_display() -> dict:
    """会話の中の枠を畳むか。管理者が保存した値 > env。知らないキー・真偽でない値は既定に寄せる。"""
    out = _chat_display_defaults()
    data = _chat_display_file()
    for k in CHAT_DISPLAY_KEYS:
        if isinstance(data.get(k), bool):
            out[k] = data[k]
    return out


def chat_display_note() -> dict:
    data = _chat_display_file()
    return ({"updated_by": str(data.get("updated_by") or ""),
             "updated_at": str(data.get("updated_at") or "")} if data else {})


#: 保存の「読んで・足して・書く」を1人ずつにする。管理者が2人同時に保存すると、
#: 同じ一時ファイルを取り合って片方が消えたり、置き換えに失敗して 400 が返ったりしていた。
#: 読む側も同じ lock を通す。Windows では、誰かが読んでいる最中の置き換えが失敗するため。
_chat_display_lock = threading.RLock()


def _replace_settings_file(tmp, p) -> None:
    """一時ファイルを本体に置き換える（中身は config.replace_atomic と同じ1本）。

    Windows では、別のプログラム（エディタ・ウイルス対策・読み取り中の別スレッド）が
    開いている瞬間に PermissionError になることがあるので、少し待って数回やり直す。
    """
    config.replace_atomic(tmp, p)


def save_chat_display(values: dict, user: str | None = None) -> dict:
    """管理者が決めた値を保存する。真偽以外は ValueError（保存しない）。

    書き込みは一時ファイルからの置き換え。途中で落ちても、読めない設定ファイルが残らない。
    一時ファイル名はプロセスとスレッドごとに変える（ほかの設定ファイルの書き方と同じ）。
    """
    for k, label in CHAT_DISPLAY_KEYS.items():
        if k in values and not isinstance(values[k], bool):
            raise ValueError(f"「{label}を畳む」は true / false で指定してください。")
    with _chat_display_lock:
        cur = chat_display()
        for k in CHAT_DISPLAY_KEYS:
            if k in values:
                cur[k] = values[k]
        p = config.CHAT_DISPLAY_FILE
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(yaml.safe_dump({**cur, "updated_by": user or "", "updated_at": chats.now()},
                                      allow_unicode=True, sort_keys=False), encoding="utf-8")
        _replace_settings_file(tmp, p)
        return chat_display()


# --- カタログに登録できる人（管理者メニュー → 画面） --------------------------------------
# チャットの登録カード（用語集・例文）からカタログを書き換えてよい人の、ログインIDの一覧。
# 管理者はいつでも可。env の CATALOG_OPEN_CONTRIB が true なら全員可で、この一覧は使わない。
# 判定そのものは _may_contribute_catalog の1か所（用語集も例文も同じ）。

CATALOG_CONTRIB_MAX = 500          # 一覧に置ける人数
CATALOG_CONTRIB_NAME_MAX = 100     # 1人分のログインIDの長さ
_catalog_contrib_lock = threading.RLock()   # 読む側も通す（画面の決めごとと同じ理由）


def _catalog_contrib_file() -> dict:
    p = config.CATALOG_CONTRIB_FILE
    with _catalog_contrib_lock:
        if not p.exists():
            return {}
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"[display] カタログに登録できる人の一覧を読めませんでした: {p} ({e})")
            return {}
    if not isinstance(data, dict):
        print(f"[display] カタログに登録できる人の一覧の形が違うため、無い扱いにします: {p}")
        return {}
    return data


def _tidy_contrib_users(values) -> list[str]:
    """ログインIDの一覧を整える。前後の空白を落とし、空と重複（大文字小文字は同じ扱い）を除く。

    形が違えば ValueError。並びは書いた順のまま（管理者が見て分かるように）。
    """
    if not isinstance(values, (list, tuple)):
        raise ValueError("ログインIDは一覧（1行に1人）で指定してください。")
    out, seen = [], set()
    for v in values:
        if not isinstance(v, str):
            raise ValueError("ログインIDは文字で指定してください。")
        name = v.strip()
        if not name:
            continue
        if len(name) > CATALOG_CONTRIB_NAME_MAX:
            raise ValueError(f"ログインIDが長すぎます（{CATALOG_CONTRIB_NAME_MAX}字まで）: {name[:20]}…")
        if any(ord(ch) < 32 for ch in name):
            raise ValueError(f"ログインIDに使えない文字が入っています: {name[:20]}…")
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name)
    return out


def catalog_contrib_users() -> list[str]:
    """一覧（保存した並びのまま）。ファイルが無い・壊れている・形が違うときは空。

    形が違えば一覧ごと無い扱いにする（一部だけ効かせない）。手で直した人が気づけるように警告は出す。
    """
    try:
        return _tidy_contrib_users(_catalog_contrib_file().get("users") or [])
    except ValueError as e:
        print(f"[display] カタログに登録できる人の一覧の形が違うため、無い扱いにします: "
              f"{config.CATALOG_CONTRIB_FILE} ({e})")
        return []


def catalog_contrib_note() -> dict:
    data = _catalog_contrib_file()
    return ({"updated_by": str(data.get("updated_by") or ""),
             "updated_at": str(data.get("updated_at") or "")} if data else {})


def save_catalog_contrib(values, user: str | None = None) -> list[str]:
    """一覧を保存する。形が違えば ValueError（保存しない）。書き込みは一時ファイルからの置き換え。"""
    users = _tidy_contrib_users(values)
    if len(users) > CATALOG_CONTRIB_MAX:
        raise ValueError(f"一覧に置けるのは {CATALOG_CONTRIB_MAX} 人までです。")
    with _catalog_contrib_lock:
        p = config.CATALOG_CONTRIB_FILE
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(yaml.safe_dump({"users": users, "updated_by": user or "", "updated_at": chats.now()},
                                      allow_unicode=True, sort_keys=False), encoding="utf-8")
        _replace_settings_file(tmp, p)
    return catalog_contrib_users()


def in_catalog_contrib(username: str | None) -> bool:
    """一覧にある人か。大文字小文字は区別しない（ログインIDの揺れを吸収する）。"""
    name = (username or "").strip().lower()
    return bool(name) and name in {u.lower() for u in catalog_contrib_users()}


#: 「忘れて」の意図。本文が減る書き直しは、これが質問に無ければ捨てる（AIが黙って落とすのを防ぐ）。
#: ふつうの質問に出てくる言葉（更新・違う・やめる）は入れない。入れると、関係のない質問のたびに
#: 守りが外れて、パーソナライズが黙って消える。
_MEMORY_FORGET_WORDS = ("忘れて", "忘れる", "消して", "削除して", "覚えないで", "覚えなくて",
                        "もう違う", "もういらな", "要らな", "間違い", "間違っ")


def _memory_path(user):
    return config.USER_META_DIR / _key(user) / "memory.yaml"


def _memory_raw(user) -> tuple[dict, bool]:
    """({"text": str, "updated_at": str}, 壊れているか)。壊れていれば空を返し、足す・書き直す側は止める。"""
    empty = {"text": "", "updated_at": "", "profile": {}}
    if user is None:
        return empty, False
    p = _memory_path(user)
    if not p.exists():
        return empty, False
    with _memory_lock:
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"[memory] 読めませんでした: {p} ({e})")
            return empty, True
    if not isinstance(data, dict):
        return empty, True
    text = data.get("text")
    if text is None and isinstance(data.get("items"), list):
        # 以前の形（1件ずつ）。本文にまとめて読む（次の保存で新しい形になる）
        text = "\n".join(f"- {i.get('text')}" for i in data["items"]
                         if isinstance(i, dict) and str(i.get("text") or "").strip())
    if not isinstance(text, str):
        return empty, True
    return {"text": _memory_clean(text), "updated_at": str(data.get("updated_at") or ""),
            "profile": normalize_profile(data.get("profile"))}, False


def memory_load(user) -> dict:
    return _memory_raw(user)[0]


# --- 本人の情報（部・課・氏名・TEL・mail。本人が登録する枠） -----------------------------------
# AI が会話から書き直す本文とは別に、memory.yaml の profile に持つ。書き直し・「全部消す」では消えない。
# 「自分の部署」「自分にメール」の手がかりとして AI に渡し、who_am_i にも載せる。

PROFILE_FIELDS = (("dept", "部"), ("section", "課"), ("name", "氏名"), ("tel", "TEL"), ("mail", "mail"))
_PROFILE_MAX = 100
_PROFILE_MAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PROFILE_TEL = re.compile(r"^(?=.*[0-9])[0-9+()\-\s内線.]{3,40}$")
#: TEL の区切りに使われがちな長音・ダッシュ類をハイフンに（NFKC では揃わない）
_TEL_DASHES = str.maketrans({c: "-" for c in "ー−‐‑‒–—―"})


def normalize_profile(raw) -> dict:
    """本人の情報を文字列だけの辞書に揃える。空の項目と知らない項目は持たない。"""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for key, _label in PROFILE_FIELDS:
        v = str(raw.get(key) or "")
        if key in ("tel", "mail"):
            # 全角で打たれた番号・アドレス（０３－…、ｔａｒｏ＠…）を半角に揃える。揃えないと検査で弾かれ、
            # 案内文には「＋」と全角で書いてあるのに全角は通らない、という食い違いになる（点検 2026-11-03）
            v = unicodedata.normalize("NFKC", v)
            if key == "tel":
                v = v.translate(_TEL_DASHES)
        v = " ".join(v.split())[:_PROFILE_MAX]
        if v:
            out[key] = v
    return out


def profile_errors(prof: dict) -> str:
    """保存前の検査。問題があれば利用者向けの文、無ければ空。"""
    mail = prof.get("mail", "")
    if mail and not _PROFILE_MAIL.match(mail):
        return "mail の形が正しくありません（例: taro@example.com）。"
    tel = prof.get("tel", "")
    if tel and not _PROFILE_TEL.match(tel):
        return "TEL は数字・ハイフン・括弧・＋（内線は「内線123」のように）で入力してください。"
    return ""


def profile_lines(prof: dict) -> list[str]:
    """「部: 製造部」の形の並び（画面の一覧と AI への渡し方で共用）。"""
    return [f"{label}: {prof[key]}" for key, label in PROFILE_FIELDS if prof.get(key)]


def _memory_save(user, data: dict) -> None:
    """一時ファイルに書いてから置き換える（書きかけを読まれない・途中で落ちても前の中身が残る）。

    本人の情報（profile）は、本文を書き換えるどの経路でも引き継いで書く（落とすと本人の登録が消える）。
    """
    p = _memory_path(user)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    body = {"text": data.get("text") or "", "updated_at": data.get("updated_at") or ""}
    prof = normalize_profile(data.get("profile"))
    if prof:
        body["profile"] = prof
    tmp.write_text(yaml.safe_dump(body, allow_unicode=True, sort_keys=False), encoding="utf-8")
    config.replace_atomic(tmp, p)


def _memory_clean(text) -> str:
    """本文を整える: 改行を揃え、行の前後の空白を落とし、空行を詰め、長すぎれば切る。"""
    lines = [" ".join(str(ln).split()) for ln in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln]
    out = "\n".join(lines)
    cap = int(memory_settings()["max_chars"])
    if len(out) > cap:
        head = out[:cap]
        if out[cap] == "\n" or "\n" not in head:
            out = head              # ちょうど行の切れ目 ／ 1行しかない（そのまま切る）
        else:
            out = head[:head.rfind("\n")]      # 途中で切れた行は落とす
    return out


def memory_text(user) -> str:
    return memory_load(user)["text"]


def memory_enabled(user) -> bool:
    """機能が生きていて（env）、本人が止めていない。"""
    return bool(memory_settings()["enabled"]) and user is not None and not load(user).get("memory_off")


def memory_set_text(user, text, *, force: bool = False) -> dict:
    """本文を置き換える（本人の編集・全部消す）。壊れたファイルでも本人の操作なら上書きする。

    戻り値: {"changed": bool, "text": 本文}
    """
    if user is None:
        return {"changed": False, "text": ""}
    with _memory_lock:
        data, broken = _memory_raw(user)
        if broken and not force:
            return {"changed": False, "text": data["text"]}
        new = _memory_clean(text)
        if new == data["text"] and not broken:
            return {"changed": False, "text": new}
        _memory_save(user, {"text": new, "updated_at": chats.now(), "profile": data["profile"]})
        return {"changed": True, "text": new}


def memory_apply(user, new_text, question: str = "", base=None) -> dict:
    """AIが書き直した本文を当てる。形が崩れていれば捨てる。止めていれば書かない。

    base … 書き直しを頼んだときの本文。いまの本文がそれと違えば書かない
           （AIに聞いているあいだに本人が直した・全部消したものを巻き戻さないため）。
    本文が空になる／行数が減る書き直しは、質問に「忘れて」などが無ければ捨てる
    （AIが黙ってパーソナライズを落とすのを防ぐ）。
    戻り値: {"changed": bool, "reason": str}
    """
    if user is None or not isinstance(new_text, str):
        return {"changed": False, "reason": "変更なし"}
    with _memory_lock:
        if not memory_enabled(user):
            return {"changed": False, "reason": "止めている"}
        data, broken = _memory_raw(user)
        if broken:
            print(f"[memory] 保存ファイルが読めないので、パーソナライズは書き直しません（{getattr(user, 'username', user)}）")
            return {"changed": False, "reason": "読めない"}
        new = _memory_clean(new_text)
        old = data["text"]
        if base is not None and old != _memory_clean(base):
            # 聞いているあいだに本人が直した（または別の質問の書き直しが先に入った）
            print(f"[memory] 先に本文が変わっていたので、書き直しは当てませんでした（{getattr(user, 'username', user)}）")
            return {"changed": False, "reason": "先に変わった"}
        if new == old:
            return {"changed": False, "reason": "変更なし"}
        forget = any(w in str(question or "") for w in _MEMORY_FORGET_WORDS)
        old_n = len(old.split("\n")) if old else 0
        new_n = len(new.split("\n")) if new else 0
        if old and not forget and (not new or (old_n >= 3 and new_n * 2 < old_n)):
            print(f"[memory] 本文が減る書き直し（{old_n}→{new_n}行）は捨てました（{getattr(user, 'username', user)}）")
            return {"changed": False, "reason": "減りすぎ"}
        _memory_save(user, {"text": new, "updated_at": chats.now(), "profile": data["profile"]})
        return {"changed": True, "reason": "書き直し"}


def memory_clear(user) -> None:
    """AI が覚えた本文を全部消す。本人の情報（profile）は残る（_memory_save が引き継ぐ）。"""
    memory_set_text(user, "", force=True)


def memory_profile(user) -> dict:
    """本人が登録した情報（部・課・氏名・TEL・mail）。無ければ空。"""
    return memory_load(user).get("profile") or {}


def memory_set_profile(user, raw) -> dict:
    """本人の情報を置き換える（本人の操作）。形が悪ければ ValueError。本文と更新時刻は触らない。"""
    prof = normalize_profile(raw)
    bad = profile_errors(prof)
    if bad:
        raise ValueError(bad)
    with _memory_lock:
        data, broken = _memory_raw(user)
        if broken:
            # 読めないファイルの上に書くと、読めなかった本文が空で置き換わる（memory_set_text と同じ守り）
            raise ValueError("パーソナライズの保存ファイルが読めないため、本人の情報を保存できません。"
                             "先に上の「AIが覚えていること」を保存し直してください（読めなかった中身は戻りません）。")
        _memory_save(user, {"text": data["text"], "updated_at": data["updated_at"], "profile": prof})
    return {"profile": prof}


def memory_prompt(user) -> str:
    """システムプロンプトに載せる「この利用者について」の節。無ければ空。

    本人が登録した情報（部・課・氏名・TEL・mail）は、機能が生きていれば「覚えない」でも載せる
    （自分で書いたもので、「自分の部署」「自分にメール」の手がかりになる。渡したくなければ空にする）。
    AI が覚えた本文は、本人が止めていない（memory_enabled）ときだけ。
    """
    if user is None or not memory_settings()["enabled"]:
        return ""
    prof = memory_profile(user)
    text = memory_text(user) if memory_enabled(user) else ""
    if not prof and not text:
        return ""
    parts = ["# この利用者について（パーソナライズ。会話から自動で覚え、本人が直すこともある）\n"]
    if prof:
        parts.append(
            "## 本人の情報（本人が登録したもの）\n"
            "- " + " / ".join(profile_lines(prof)) + "\n"
            "- 「自分」「自分の部署」「うちの課」はこの人を指す。社員名簿の表と突き合わせるときは氏名も手がかりにする。\n"
            "- メールの宛先や返信先に本人を入れるときは、この mail を使う（無ければ聞く）。\n")
    if text:
        parts.append(f"{text}\n")
    parts.append(
        "- 質問に書かれていない前提・好み・期間はここから補う。ただし今回の質問の指定が常に優先。\n"
        "- パーソナライズを使って答えたら、回答の末尾に「（パーソナライズ「…」を使いました）」と一言添える。\n"
        "- パーソナライズに無いことは推測で決めない。利用者が「忘れて」「もう違う」と言ったら、それは使わず、"
        "「次の回答のあとに自動で直ります。直っていなければメニューのパーソナライズで直せます」と伝える。\n\n")
    return "".join(parts)


def memory_payload(user) -> dict:
    """画面に渡す形。"""
    data, broken = _memory_raw(user)
    st = memory_settings()
    return {"enabled": bool(st["enabled"]),
            "on": memory_enabled(user),
            "text": data["text"], "updated_at": data["updated_at"],
            "profile": data["profile"],
            "profile_fields": [[k, label] for k, label in PROFILE_FIELDS],
            "broken": bool(broken),
            "max_chars": int(st["max_chars"])}


def _last_turn_texts(chat: dict) -> tuple[str, str]:
    """直近の質問と、その最終回答（文章）。最後がエラーや道具の呼び出しで終わっていれば空。"""
    q = a = ""
    for m in reversed(chat.get("messages") or []):
        role = m.get("role")
        if role == "assistant" and not a:
            c = m.get("content")
            if m.get("tool_calls") or not isinstance(c, str) or not c.strip():
                return "", ""                       # 最終回答で終わっていない
            a = c
        elif role == "user" and not a:
            return "", ""                           # 回答が無いまま終わった質問（前の質問には落ちない）
        elif role == "user" and a:
            c = m.get("content")
            q = c if isinstance(c, str) else next(
                (p.get("text", "") for p in (c or [])
                 if isinstance(p, dict) and p.get("type") == "text"), "")
            break
    return q or "", a


def memory_after_turn(user, chat_id: str, question: str, answer: str, model: str | None = None) -> dict:
    """回答のあとの書き直し（同期）。AIを1回呼び、返ってきた本文を当てる。失敗しても黙る。

    model は使うモデル（呼び元が決める: 管理者の決めごと ＞ 回答に使ったモデル）。
    """
    base = memory_text(user)          # 聞いているあいだに本人が直したら、書き戻さないための基準
    try:
        new_text = llm.extract_memory(base, question, answer, model=model)
        done = memory_apply(user, new_text, question, base=base)
    except Exception as e:
        # 別スレッドなので、ここで受け止めないと英語の例外だけが出て誰にも伝わらない
        print(f"[memory] 書き直しに失敗しました（{getattr(user, 'username', user)}）: {e}")
        return {"changed": False, "reason": "失敗"}
    if done.get("changed"):
        print(f"[memory] {getattr(user, 'username', user)}: パーソナライズを書き直しました")
    return done


#: パーソナライズの書き直しを同時に走らせる本数の上限（回答のたびに立つので上限が必要）
_memory_slots = threading.Semaphore(config.MEMORY_MAX_PARALLEL)


def _schedule_memory(user, chat: dict) -> None:
    """回答のあとに、パーソナライズの書き直しを別スレッドでAIに頼む（回答は待たせない）。

    短すぎる質問（「はい」「続けて」）では呼ばない。ただし「忘れて」「覚えて」は短くても呼ぶ。
    """
    if user is None or not memory_enabled(user) or not llm.is_configured():
        return
    q, a = _last_turn_texts(chat)
    if not a.strip() or (len(q.strip()) < 4 and not any(w in q for w in ("忘れ", "覚え"))):
        return
    # 書き直しに使うモデル: 管理者の指定（決めごと）> 回答に使ったモデル。スレッドの外で決めておく
    # 決めごとに書いたモデルが、あとで「モデル設定」の一覧から外れることがある
    # （保存のときにしか確かめていなかった）。そのままだと書き直しが毎回黙って失敗し続けるので、
    # 使えなくなっていたら、回答に使ったモデルで書き直す
    configured = memory_settings()["model"]
    if configured:
        try:
            if configured not in models.available():
                print(f"[memory] 決めごとのモデル「{configured}」はいまの一覧にありません。"
                      "回答に使ったモデルで書き直します（管理者メニューで選び直してください）。")
                configured = ""
        except Exception:
            pass                               # 一覧が取れないときは、決めごとのまま
    model = configured or models.current(user)
    # 同時に走らせる本数に上限を付ける。50人が一斉に質問すると、回答のたびに
    # 立てていた分だけAIへの問い合わせが増え、レート制限に当たって
    # 本来の回答（利用者が待っている方）まで遅くなる。溢れた分は今回は見送る
    # （次の回答でまた呼ばれる。覚え直しは1回遅れても困らない）
    if not _memory_slots.acquire(blocking=False):
        print("[memory] 書き直しが混んでいるので今回は見送りました。")
        return

    def _run():
        # 別スレッドなので、利用者をこのスレッドにも置く（トークンの記録に誰の分かを残すため）
        rag.set_current_user(user)
        try:
            memory_after_turn(user, chat.get("id") or "", q, a, model)
        finally:
            _memory_slots.release()

    threading.Thread(target=_run, daemon=True).start()


# --- モデルの選択 ----------------------------------------------------------------

def get_model(user) -> str:
    return str(load(user).get("model") or "").strip()


def set_model(user, model: str) -> None:
    set_value(user, "model", str(model or "").strip())


# ==========================================================================
# ===== 元 catalog.py
# データカタログ層。
#
# 「自動プロファイル（機械の知識）」と「サイドカーYAML（人間の知識）」を統合し、
# UI表示・ER図・LLM用 system prompt を **同じ情報源** から生成する。
#
# ファイル配置:
#   data/sales.db                                 … DB本体（読み取り専用で扱う）
#   data/sales.db.meta.yaml                       … メタ情報（全員で1つ。編集は管理者のみ）
#   data/.profile_cache/sales.db.profile.json     … 自動プロファイル（mtime+sizeで自動再生成）
#
# メタ情報(YAML)の構造:
#   title: 受注管理DB
#   description: |            # 何のデータか＋AIが知らないと間違える前提（※で始める行）
#     受注と請求。金額は明細側にしかない。
#     ※ 退職者も employees に残る。現役だけなら active_flag = 1 で絞る。
#   tables:
#     orders:
#       description: 受注明細。1行 = 1受注明細行。
#       ai_draft: true          # AI下書きのまま人間が未確認ならtrue
#       columns:
#         status: { description: 受注状態, values: { "1": 受付, "2": 出荷済 } }
#       glossary:               # そのテーブル固有の業務用語
#         有効な受注:
#           description: キャンセル以外の、実際に売上になる受注   # 自然言語だけでもよい
#           sql: status != '9'                                  # あればAIはこの式をそのまま使う
#   relationships:
#     - { from: orders.customer_id, to: customers.id, cardinality: "0..*:1" }
#       # cardinality は「子側:親側」。各側は 0..1 / 1 / 0..* / 1..*（旧 N:1 等も読める）。
#       # '1:1' は必ず引用符で囲む（裸だと YAML が 61 と読む）
#       # to には "他DBエイリアス.テーブル.列" の3要素形式も書ける
#     - { from: "明細.(工場CD, 受注NO)", to: "受注.(工場CD, 受注NO)", cardinality: "0..*:1" }
#       # 複合キーは括弧で列をまとめる（from/to の列数は同じ・対応順）
#   glossary:                   # テーブルをまたぐ業務用語だけをここに書く
#     稼働率: { description: 実働時間÷所定時間 }
#   examples:
#     - q: 今月の売上は？
#       description: 締め日は月末。キャンセルは除く   # 任意。この例の読み方をAIに伝える
#       sql: SELECT ...
# ==========================================================================
import hashlib
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import yaml

import config
import db

# =============================================================================
# メタ情報（サイドカーYAML）
# =============================================================================

_META_KEYS = ("tables", "groups", "relationships", "glossary",
              "examples", "checks", "er_layout", "tools", "builtin_tools",
              # 旧形式の読み込み互換のため残す（新規には書かない）
              "title", "description")


# カタログは全員で1つ。DBの中身が何かは人によって変わらないので、
# 定義を分けると「同じ質問なのに人によって答えが違う」ことになる。
#   data/<DB>.db.meta.yaml … 唯一のカタログ。書き換えるのは管理者だけ
#                            （画面側は web/catalog_bp.py が admin_required で守る）

def meta_path(db_path) -> Path:
    """カタログの置き場所。DBファイルの隣に同じ名前で置く。"""
    return Path(str(db_path) + ".meta.yaml")


#: 読み込んだカタログの控え。キーはファイルのパス、値は (更新時刻, 大きさ, 中身)。
#: ファイルが書き換わったら自動で読み直すので、画面から編集した内容はすぐ反映される。
_meta_cache: dict = {}
#: 読めなかったカタログ {パス: 理由}。読み取り側は空として続けるしかないので、
#: 画面に一言出すためにここへ残す（読めたら消える）
_meta_unreadable: dict = {}


def meta_broken_note() -> str:
    """カタログが読めていないときの一言（読めていれば空文字）。

    画面（マイエージェントのサイドバー）に出す。出さないと、説明も用語も無い
    状態でAIが答えていることに誰も気づけない。
    """
    if not _meta_unreadable:
        return ""
    names = "、".join(sorted(Path(p).name for p in _meta_unreadable))
    return (f"カタログのファイルが読めていません（{names}）。"
            "表や用語の説明がAIに渡らないため、回答の精度が落ちます。"
            "管理者に知らせてください。")


def meta_broken(db_path) -> str | None:
    """このDBのカタログだけ、読めているかを見る（読めていれば None）。

    管理者のカタログ画面は「まだ何も書いていない」のか「壊れて読めない」のかを
    見分けられず、後者でも何も出なかった。控え（_meta_unreadable）を見るだけで、
    ここで読み直しはしない。
    """
    return _meta_unreadable.get(str(meta_path(db_path)))


class MetaUnreadable(RuntimeError):
    """カタログのファイルが壊れていて読めない。

    読む側（プロンプト・ER図・一覧）は「説明が無い」として動いてよいが、
    書くために読む側はこれを受け取って断る。断らずに空として保存すると、
    書かれていた説明・用語・例文・検算がまるごと消える。
    """


def _read_yaml(p: Path, strict: bool = False) -> dict:
    """カタログのYAMLを読む。同じファイルの2度目以降は控えを返す。

    1画面を描くのに同じファイルを何度も読むことがある（ER図の候補・結合の相手先・
    ユーザー定義ツールの収集などが、それぞれ全DBのカタログを見に行くため）。
    DBが増えるとこれが効いてきて、21DBでは1画面で66回のパースが走り、
    表示に2.4秒かかっていた。YAMLの解釈は重いので、ここで一度だけにする。

    更新時刻と大きさが変わっていれば読み直すので、外部のエディタで直しても効く。
    """
    try:
        st = p.stat()
    except OSError:
        _meta_cache.pop(str(p), None)
        return {}
    key = str(p)
    hit = _meta_cache.get(key)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        # 控えが使える＝この中身は読めている。壊れていた印が残っていたら下ろす
        # （控えから戻したときは更新時刻も元に戻るので、この道を通る）
        _meta_unreadable.pop(key, None)
        return hit[2]
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[catalog] メタ情報を読めませんでした: {p} ({e})")
        # 読めなかったことを覚えておく。読み取り側（AI・チャット画面）は
        # 空のカタログとして続けるしかないが、黙って続けると「説明も用語も
        # 無い状態で答えている」ことに誰も気づけない。画面に一言出すために使う
        _meta_unreadable[str(p)] = str(e)[:200]
        if strict:
            raise MetaUnreadable(
                f"カタログのファイルが壊れていて読めません（{p.name}）。"
                "このまま保存すると、書かれていた説明・用語・例文・検算が"
                "すべて消えるため、保存を中止しました。"
                "ファイルを直すか、隣の .bak から戻してから操作してください。"
                f"（読めなかった理由: {e}）") from e
        return {}
    _meta_unreadable.pop(str(p), None)     # 読めたので「壊れている」印を下ろす
    # 控えは読み取り専用のつもりで扱う。呼び出し側が書き換えると次の人に伝染するため、
    # 書き込みは必ず save_meta を通す決まりにしている（画面もそうしている）。
    _meta_cache[key] = (st.st_mtime_ns, st.st_size, data)
    return data


def load_meta(db_path) -> dict:
    """カタログを読む（全員が同じものを見る）。

    戻り値は控え（キャッシュ）そのものなので、**書き換えてはいけない**。
    書き換えると、同じファイルを読んだ他の画面にもその変更が漏れる。
    編集して save_meta に渡すときは load_meta_for_edit を使うこと。
    """
    return _read_yaml(meta_path(db_path))


#: カタログ（meta.yaml）の「読む → 直す → 丸ごと書く」を、ファイルごとに直列にする鍵。
#: 鍵が無いと、2人が同時に保存したとき（管理者が表の説明を保存しているあいだに、
#: 別の人がチャットから用語を登録する等）、後から書いた方が相手の変更を消してしまう。
_meta_locks: dict[str, threading.RLock] = {}
_meta_locks_guard = threading.Lock()
#: このスレッドが編集のために取った鍵（load_meta_for_edit → save_meta の対）
_meta_held = threading.local()
#: 鍵を待つ上限。これを超えたら「いま別の人が保存しています」と返す（ずっと待たせない）
META_LOCK_WAIT_SEC = 20


class MetaBusy(Exception):
    """カタログが別の保存で使われていて、待ち時間内に取れなかった。"""


def _meta_lock(target) -> threading.RLock:
    key = str(target).lower()          # Windows は大文字小文字を区別しない
    with _meta_locks_guard:
        lk = _meta_locks.get(key)
        if lk is None:
            lk = _meta_locks[key] = threading.RLock()
        return lk


def _meta_held_stack() -> list:
    st = getattr(_meta_held, "stack", None)
    if st is None:
        st = _meta_held.stack = []
    return st


def release_meta_locks() -> None:
    """このスレッドが取ったまま放していない鍵を、全部放す。

    保存まで進まずに終わった（入力の検査で 400、印のずれで 409 など）ときの後始末。
    画面からの保存は create_app の後始末でここを通る。
    """
    st = _meta_held_stack()
    while st:
        _key, lk = st.pop()
        try:
            lk.release()
        except RuntimeError:
            pass


def release_meta_lock(db_path) -> None:
    """このファイルの鍵を1つだけ放す（保存しないで終わる経路の後始末）。

    呼び出し元がさらに外側で鍵を持っていることがあるので、全部は放さない。
    """
    key = str(meta_path(db_path)).lower()
    st = _meta_held_stack()
    for i in range(len(st) - 1, -1, -1):
        if st[i][0] == key:
            _key, lk = st.pop(i)
            try:
                lk.release()
            except RuntimeError:
                pass
            return


def load_meta_for_edit(db_path) -> dict:
    """編集するためにカタログを読む。控えとは切り離した複製を返す。

    画面からの保存は「読む → 一部を書き換える → save_meta」という流れで、
    そのまま控えを渡すと保存前の途中状態が他の画面へ漏れる。
    ここで複製しておけば、保存が終わるまで控えは元のままでいられる。

    読んだ時点でこのファイルの鍵を取り、save_meta で放す（放し忘れは
    リクエストの後始末 release_meta_locks で必ず放す）。
    """
    import copy
    target = meta_path(db_path)
    lk = _meta_lock(target)
    if not lk.acquire(timeout=META_LOCK_WAIT_SEC):
        raise MetaBusy("いま別の人がカタログを保存しています。少し待ってから、もう一度お試しください。")
    _meta_held_stack().append((str(target).lower(), lk))
    try:
        # 書くために読むので strict。壊れていたら空として通さず、その場で止める
        return copy.deepcopy(_read_yaml(target, strict=True))
    except Exception:
        release_meta_locks()          # 読めなかったので、鍵は持ったままにしない
        raise


def merge_caveats(description, caveats) -> str:
    """説明と、かつて別欄だった注意書き(caveats)を1つの文章にする。

    以前は「説明」と「注意書き（1行に1つ）」の2欄だったが、AIへの渡り方は
    同じ場所に続けて書かれた文章で、分ける意味が薄かった。いまは「説明」1欄で、
    注意したい事実は行頭に ※ を付けて書く。古いYAMLの caveats はここで合流させる。
    """
    lines = [str(description or "").strip()]
    for c in (caveats or []):
        c = str(c or "").strip()
        if c:
            lines.append(c if c.startswith(("※", "⚠")) else f"※ {c}")
    return "\n".join(l for l in lines if l)


def db_groups(meta: dict) -> dict:
    """まとまり（表名の接頭辞）ごとのメモ。{prefix: {description}}

    まとまりの名前は表名の接頭辞そのもので、別の表示名は持たない
    （名前を2つ持つと、どちらを信じるかという問題が生まれるだけ）。
    「データ全体の説明」という欄も持たない。全体に書かれた文章は対象の
    入れ替えに追随できず腐るため、知識は必ず対象物（表・まとまり・用語）に
    付ける。まとまりのメモは、そのまとまりの表を選んでいるときだけAIに渡る。
    """
    out = {}
    for k, v in (meta.get("groups") or {}).items():
        if isinstance(v, dict):
            out[str(k)] = {"description": str(v.get("description") or "")}
    return out


def section_stamp(meta: dict, kind: str) -> str:
    """用語集・例文・検算の「いまの中身」を短い印にする。

    画面はその節を丸ごと置き換えて保存するので、開いてから保存するまでの間に
    別の経路（チャットの登録カード・別の管理者）で足されたものが黙って消える。
    開いたときの印を持たせて、変わっていたら保存を断るための材料。

    用語は「全体の用語」と「表ごとの用語」があり、画面はその両方を一度に
    受け持つので、まとめて1つの印にする。
    """
    if kind == "glossary":
        data = {"": db_glossary(meta),
                **{t: table_glossary(meta, t) for t in (meta.get("tables") or {})}}
        data = {k: v for k, v in data.items() if v}
    elif kind == "examples":
        data = meta.get("examples") or []
    elif kind == "checks":
        data = meta.get("checks") or []
    else:
        raise ValueError(f"unknown kind: {kind}")
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def save_meta(db_path, meta: dict) -> None:
    """カタログを保存する（内容をまるごと書く）。呼べるのは管理者の画面だけ。

    load_meta_for_edit で取った鍵を、書き終えたところで放す。
    読まずにいきなり保存する経路（作り直しなど）では、ここで短く取って放す。
    """
    target = meta_path(db_path)
    st = _meta_held_stack()
    held = next((i for i in range(len(st) - 1, -1, -1) if st[i][0] == str(target).lower()), None)
    if held is None:
        lk = _meta_lock(target)
        if not lk.acquire(timeout=META_LOCK_WAIT_SEC):
            raise MetaBusy("いま別の人がカタログを保存しています。少し待ってから、もう一度お試しください。")
        st.append((str(target).lower(), lk))
        held = len(st) - 1
    try:
        _save_meta_locked(target, meta)
    finally:
        _key, lk = st.pop(held)
        try:
            lk.release()
        except RuntimeError:
            pass


def _save_meta_locked(target, meta: dict) -> None:
    """save_meta の本体（鍵を持っている前提で書く）。"""
    # 保存したら控えを捨てる。更新時刻でも気づけるが、
    # 同じ秒内に読み書きが続くと取りこぼすことがあるため明示的に消す。
    _meta_cache.pop(str(target), None)
    # 説明は1欄。古い caveats が残っていれば説明に合流させてから書く
    if meta.get("caveats"):
        meta["description"] = merge_caveats(meta.get("description"), meta.get("caveats"))
        meta.pop("caveats", None)
    cleaned = {}
    for k in _META_KEYS:
        v = meta.get(k)
        if v in (None, "", [], {}):
            continue
        cleaned[k] = v

    if not cleaned:
        config.write_text_atomic(target, "")
        return
    config.write_text_atomic(
        target,
        yaml.dump(cleaned, Dumper=_MetaDumper, allow_unicode=True, sort_keys=False,
                  default_flow_style=False))


class _MetaDumper(yaml.SafeDumper):
    """複数行の文字列（説明・SQL）は '...' の折り返しではなく | ブロックで書く。
    手で開いて読める・直せるファイルにしておくため。"""


def _repr_str(dumper, data: str):
    if "\n" in data:
        # 行末の空白があると PyYAML は | を使えず引用符に落ちるので、先に落とす
        data = "\n".join(l.rstrip() for l in data.splitlines())
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_MetaDumper.add_representer(str, _repr_str)


# =============================================================================
# 業務用語（用語集）
# =============================================================================
#
# 用語は「テーブル固有」と「テーブルをまたぐもの」の2種類あるので、置き場所も2つ。
#   meta["tables"][テーブル名]["glossary"]  … そのテーブルの用語（基本はこちら）
#   meta["glossary"]                        … 複数テーブルにまたがる用語
# テーブル側に置くと、そのテーブルが選択されているときだけプロンプトに載る。
#
# 1つの用語は次の2つを持つ。どちらか一方だけでもよい。
#   description … 自然言語の説明（AIはこれを読んで自分でSQLを組み立てる）
#   sql         … SQLの条件式や計算式（あればAIはこの式をそのまま使う）

def normalize_glossary(gl) -> dict:
    """用語集を {用語: {"description":…, "sql":…}} の形に揃える。

    値は必ず辞書。手でYAMLを書いて文字列になっていた場合は「説明」として扱う。
    以前はSQL式として扱っていたが、説明文が書かれていると
    「この式をそのまま使う」とAIに渡してしまい、構文エラーのSQLを作らせていた。
    説明として扱えば、間違っていてもAIが列情報から組み立て直せる。
    """
    out = {}
    for term, val in (gl or {}).items():
        term = str(term).strip()
        if not term:
            continue
        if isinstance(val, dict):
            desc = str(val.get("description") or "").strip()
            sql = str(val.get("sql") or "").strip()
            lock = lock_fields(val)                  # ロック（確定）の印は落とさない
        else:
            print(f"[catalog] 用語 '{term}' が古い書き方です。説明として扱います。")
            desc, sql = str(val or "").strip(), ""
            lock = {}
        if desc or sql:
            out[term] = {"description": desc, "sql": sql, **lock}
    return out


# --- ロック（確定した用語・例文を変えさせない） ------------------------------------------
# 用語・例文の項目に locked / locked_by / locked_at を持たせる。AIへのプロンプトには出さない。
# ロック中の項目は、カタログ画面の保存・チャットの登録カード・AIの提案ツールのどこからも
# 変更・削除できない。解除はカタログ画面の鍵マーク（管理者）だけ。

LOCK_KEYS = ("locked", "locked_by", "locked_at")


def is_locked(entry) -> bool:
    """用語・例文がロック（確定）されているか。"""
    return bool(isinstance(entry, dict) and entry.get("locked"))


def lock_fields(entry) -> dict:
    """ロックの印（掛かっているか・誰が・いつ）だけを取り出す。掛かっていなければ空。"""
    if not is_locked(entry):
        return {}
    return {"locked": True, "locked_by": str(entry.get("locked_by") or ""),
            "locked_at": str(entry.get("locked_at") or "")}


def strip_lock(entry) -> dict:
    """ロックの印を除いた中身（説明・SQL・質問文）。変わったかどうかの比較と履歴に使う。"""
    return {k: v for k, v in (entry or {}).items() if k not in LOCK_KEYS}


def with_lock(entry: dict, locked: bool, before, user: str) -> dict:
    """項目にロックの印を付け外しした写しを返す。

    前から掛かっていれば「誰が・いつ」は引き継ぐ（保存のたびに記録が新しくならないように）。
    新しく掛けるときは、いまの利用者と時刻を記す。
    """
    out = strip_lock(entry)
    if locked:
        out.update(lock_fields(before) or {
            "locked": True, "locked_by": str(user or ""),
            "locked_at": datetime.now().isoformat(timespec="seconds")})
    return out


def lock_violation(before: dict, after: dict, what: str) -> str:
    """ロック中の項目を変える・消す保存になっていないか。問題があれば利用者向けの文、無ければ空。

    解除（locked を外す）は同じ保存の中で認める。画面では解除の操作を挟まないと欄が開かないので、
    解除して保存した時点で本人は意識して変えている。
    """
    for key, old in (before or {}).items():
        if not is_locked(old):
            continue
        new = (after or {}).get(key)
        if new is None:
            return f"{what}「{key}」はロック中なので削除できません。先にロックを解除してください。"
        if is_locked(new) and strip_lock(new) != strip_lock(old):
            return f"{what}「{key}」はロック中なので変更できません。先にロックを解除してください。"
    return ""


def table_glossary(meta: dict, tname: str) -> dict:
    """テーブル固有の用語。"""
    return normalize_glossary(((meta.get("tables") or {}).get(tname) or {}).get("glossary"))


def db_glossary(meta: dict) -> dict:
    """テーブルをまたぐ用語。"""
    return normalize_glossary(meta.get("glossary"))


def set_table_glossary(meta: dict, tname: str, gl: dict) -> None:
    """テーブル固有の用語を書き戻す（空なら削除）。"""
    tm = meta.setdefault("tables", {}).setdefault(tname, {})
    if gl:
        tm["glossary"] = gl
    else:
        tm.pop("glossary", None)
        if not tm:
            meta["tables"].pop(tname, None)


def glossary_lines(gl: dict) -> list[str]:
    """プロンプトに載せる用語の行。"""
    lines = []
    for term, e in gl.items():
        desc, sql = e.get("description") or "", e.get("sql") or ""
        lines.append(f"- {term}: {desc}" if desc else f"- {term}:")
        if sql:
            lines.append(f"    SQL式: {sql}   ← この式をそのまま使う")
        else:
            lines.append("    （SQL式は未登録。上の列情報をもとに自分で組み立てる）")
    return lines


def glossary_count(meta: dict) -> int:
    """DB全体＋全テーブルの用語数。"""
    n = len(db_glossary(meta))
    for tname in (meta.get("tables") or {}):
        n += len(table_glossary(meta, tname))
    return n


# =============================================================================
# 自動プロファイル
# =============================================================================

def _qi(name: str) -> str:
    """SQLite識別子のクオート。"""
    return '"' + str(name).replace('"', '""') + '"'


def _profile_key(db_path) -> dict:
    """表の一覧の控えが「いまのDBから作ったもの」かを見分ける印。

    本体ファイルと WAL の作業ファイル（統合.db-wal）の更新時刻と大きさ。
    WAL のとき、書き込みはまず -wal に積まれ、本体は後でまとめて書き戻される
    （チェックポイント）。本体だけを見ていると、取り込んだのに印が変わらず、
    古い控えが「新しい」と判定される時間ができる。-wal も見れば、書いた瞬間に
    印が変わる。
    0バイトの -wal は「無い」のと同じ扱いにする（読み取り専用の接続が空の -wal を
    作り、書き込みの接続が最後に閉じると消す。中身は無いので本体と同じ）。

    SQLite の PRAGMA data_version は使わない。あの番号は「同じ接続で前に読んだ
    値と比べる」ためのもので、毎回新しい接続で読むと常に同じ値が返る
    （一時DBで実測。前はこれを印に入れていたが、効いていなかった）。
    v は控えの構造の版。上げると古い控えは差分更新で作り直される。
    """
    p = Path(db_path)
    st = p.stat()
    key = {"v": 4, "mtime": st.st_mtime, "size": st.st_size, "wal": None}
    try:
        ws = p.with_name(p.name + "-wal").stat()
        if ws.st_size > 0:
            key["wal"] = [ws.st_mtime, ws.st_size]
    except OSError:
        pass
    return key


def _cache_path(db_path) -> Path:
    return config.PROFILE_CACHE_DIR / (Path(db_path).name + ".profile.json")


def _make_timeout(conn: sqlite3.Connection, seconds: float):
    """接続にタイムアウトを仕掛け、クエリごとに呼ぶ reset 関数を返す。"""
    box = {"t": time.time()}
    conn.set_progress_handler(lambda: 1 if (time.time() - box["t"]) > seconds else 0, 100000)

    def reset():
        box["t"] = time.time()
    return reset


def _profile_table(conn: sqlite3.Connection, name: str, reset,
                   with_stats: bool = True) -> dict:
    t = _qi(name)
    info: dict = {"columns": [], "fks": [], "row_count": None,
                  "sample_columns": [], "sample_rows": [], "col_stats": {},
                  # 途中の1つでも読めなかったら立てる目印。控えを残さない判断に使う
                  # （欠けたまま控えにすると、DBが変わるまで行数不明・値の例なしが続く）
                  "degraded": False}

    reset()
    # PRAGMA table_info の pk は 0=非キー / 1以上=複合主キー内の順番。
    # 複合キーの構成順は「1行が何を表すか」の手がかりになるので pk_seq に残す。
    for cid, cname, ctype, notnull, dflt, pk in conn.execute(f"PRAGMA table_info({t})"):
        info["columns"].append({"name": cname, "type": ctype or "", "notnull": bool(notnull),
                                "pk": bool(pk), "pk_seq": int(pk or 0)})

    reset()
    try:
        for row in conn.execute(f"PRAGMA foreign_key_list({t})"):
            # (id, seq, table, from, to, on_update, on_delete, match)
            info["fks"].append({"from": row[3], "table": row[2], "to": row[4] or "id"})
    except sqlite3.Error:
        info["degraded"] = True

    reset()
    try:
        info["row_count"] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    except sqlite3.Error:
        info["degraded"] = True    # タイムアウト等 → 行数不明のまま続けるが控えは残さない

    reset()
    try:
        cur = conn.execute(f"SELECT * FROM {t} LIMIT {config.PROFILE_SAMPLE_ROWS}")
        info["sample_columns"] = [d[0] for d in cur.description] if cur.description else []
        info["sample_rows"] = [[_jsonable(v) for v in r] for r in cur.fetchall()]
    except sqlite3.Error:
        info["degraded"] = True

    # 列統計（巨大テーブルはスキップ）。ここが作り直しの時間のほとんどを占めるので、
    # 中身が変わっていない表では飛ばして、前回数えたものを持ち越す
    rc = info["row_count"]
    if with_stats and rc is not None and rc <= config.PROFILE_STATS_MAX_ROWS and rc > 0:
        limit = config.PROFILE_LOW_CARDINALITY
        for col in info["columns"]:
            c = _qi(col["name"])
            stat: dict = {}
            reset()
            try:
                vals = conn.execute(
                    f"SELECT {c} AS v, COUNT(*) AS n FROM {t} GROUP BY 1 ORDER BY n DESC LIMIT {limit + 1}"
                ).fetchall()
                if len(vals) <= limit:
                    stat["values"] = [[_jsonable(v), n] for v, n in vals]
                else:
                    reset()
                    mn, mx = conn.execute(f"SELECT MIN({c}), MAX({c}) FROM {t}").fetchone()
                    stat["min"], stat["max"] = _jsonable(mn), _jsonable(mx)
            except sqlite3.Error:
                info["degraded"] = True
            if stat:
                info["col_stats"][col["name"]] = stat
    return info


def _jsonable(v):
    if isinstance(v, bytes):
        return f"<BLOB {len(v)} bytes>"
    return v


def _unreadable_table(typ: str, e: Exception) -> dict:
    """読めなかった表・ビューの分（列も行数も分からない。error に理由）。"""
    return {"type": typ, "error": str(e), "columns": [], "fks": [], "row_count": None,
            "sample_columns": [], "sample_rows": [], "col_stats": {}}


def _transient_broken(tables: dict) -> list[str]:
    """控えに残してはいけない表の名前。

    一時的に読めなかった表（取り込みと重なった・時間切れ）は、残すと DB が変わるまで
    「列も行数も分からない表」が AI にも画面にも出続けるので残さない。
    一方、壊れたビュー（土台の表が消えて定義の SQL が通らない）は DB が変わるまで直らない
    ＝ DB が変われば印も変わって測り直す。残してよい。残さないと、壊れたビューが1つあるだけで
    呼ばれるたびに全部を測り直す（本番では1回45秒）か、差分更新が丸ごと失敗して前の控えが
    返り続け、その後に取り込んだ表がいつまでも一覧に出なかった（点検 2026-11-03）。
    """
    out = []
    for name, v in tables.items():
        if v.get("degraded"):
            out.append(name)
        elif v.get("error"):
            if v.get("type") != "view" or re.search(r"locked|busy|interrupted", str(v["error"])):
                out.append(name)
    return out


#: 表の一覧の作り直しを、DBごとに1本ずつにする鍵。
#: 取り込みの直後は全員の控えが同時に古くなるので、鍵が無いと50人ぶんの
#: 作り直しが同時に走り（本番の 700MB では1回45秒）、その間ずっと画面が返らない。
#: 1本目が作り終われば、待っていた人は控えを読むだけで済む。
_profile_locks: dict = {}
_profile_locks_guard = threading.Lock()


def _profile_lock(db_path) -> threading.Lock:
    key = str(db_path).lower()
    with _profile_locks_guard:
        lk = _profile_locks.get(key)
        if lk is None:
            lk = _profile_locks[key] = threading.Lock()
        return lk


# --- 「数え直し待ち」の印 -----------------------------------------------------------
#
# 質問のときの取り込み直しは、表を1つ取り込むたびに控えを更新せず、全部終わってから
# まとめて1回だけ更新する（全表の読み直しを、取り込んだ表の数だけ繰り返さないため）。
# そのあいだに別の人の処理が控えを更新すると、「行数も列も同じで、値だけ変わった表」は
# 中身が変わったと気づけず、値の分布が古いまま持ち越される。それを防ぐため、取り込んだ表の
# 名前をここに書いておき、控えを更新する人が誰であっても、その表は必ず数え直す。
# ファイルに書くので、まとめての更新の前にアプリが止まっても印は残る。
# 印の読み書きは、控えの鍵（_profile_lock）の中で行う。

def _recount_path(db_path) -> Path:
    return config.PROFILE_CACHE_DIR / (Path(db_path).name + ".recount.json")


def _recount_waiting(db_path) -> set:
    """数え直し待ちの表（取り込んだが、控えの値の分布をまだ数え直していない表）の名前。"""
    try:
        data = json.loads(_recount_path(db_path).read_text(encoding="utf-8"))
    except Exception:
        return set()
    return {str(x) for x in data} if isinstance(data, list) else set()


def _recount_write(db_path, names: set) -> None:
    p = _recount_path(db_path)
    if names:
        config.PROFILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        config.write_text_atomic(p, json.dumps(sorted(names), ensure_ascii=False))
    else:
        p.unlink(missing_ok=True)


def _recount_done(db_path, names: set) -> None:
    """数え直しが済んだ表の印を消す（控えを書けたあとに、控えの鍵の中で呼ぶ）。"""
    if not names:
        return
    try:
        _recount_write(db_path, _recount_waiting(db_path) - names)
    except OSError as e:
        # 消せなくても害は無い（次の更新でその表をもう一度数え直すだけ）
        print(f"[catalog] 数え直し待ちの印を消せませんでした: {e}")


def mark_recount(db_path, tables) -> None:
    """取り込んだ表に「数え直し待ち」の印を付ける（控えの更新をあとでまとめて行うとき用）。

    取り込みが終わったあと、取り込みの鍵の外で呼ぶ（控えの鍵を待つことがあるため）。
    """
    db_path = Path(db_path)
    add = {tables} if isinstance(tables, str) else {str(t) for t in (tables or ())}
    if not add:
        return
    with _profile_lock(db_path):
        cur = _recount_waiting(db_path)
        if not add <= cur:
            _recount_write(db_path, cur | add)


def refresh_profile(db_path, changed=()) -> None:
    """取り込み・改名・削除のあとに、表の一覧の控えを更新する。

    全部を測り直すと本番（672MB・121表）で45秒かかるが、その大半は「値の分布
    （よく出る値・最小と最大）」を列ごとに数えている時間で、名前・列・行数・
    値の例は121表ぶんでも 0.4 秒で読める。

    そこで、名前・列・行数・値の例は毎回すべての表について読み直し、重い
    「値の分布」は、いま触った表（changed）と、行数や列が前回と変わっていた表
    だけ数え直す。変わっていない表は前回の分をそのまま持ち越す。
    こうすると「どの表・どの列があるか」「何行あるか」は常に最新になり、
    取り込みのたびに45秒待つこともない。
    """
    db_path = Path(db_path)
    want = {changed} if isinstance(changed, str) else {str(c) for c in (changed or ())}
    with _profile_lock(db_path):
        _refresh_profile_locked(db_path, want)


def _refresh_profile_locked(db_path: Path, want: set) -> str:
    """refresh_profile の本体（鍵を取った状態で呼ぶ）。

    profile_db も「控えはあるが印が古い」ときにここを使う（全部を測り直さない）。
    戻り値:
      "written" … 控えを書いた
      "kept"    … 測っている間に書き込みがあった／一時的に読めなかった。前の控えは
                  残した（印が合わないので、次に読んだ人がもう一度差分更新する）
      "none"    … 控えが無い、または読めなかった表があって控えを消した（次は全部作り直し）
    """
    cache = _cache_path(db_path)
    old_doc = _read_cache(cache)
    old = (old_doc or {}).get("tables") or {}      # 控えが無い＝全部数える（初回と同じ）
    # 取り込み済みで、まだ数え直していない表（mark_recount）。呼んだ人が誰でも、ここで数え直す
    waiting = _recount_waiting(db_path)
    want = set(want) | waiting
    # 測っている間に別の書き込みが入ったら、古い中身で控えを書かずに1回だけ測り直す
    # （取り込みが続いている最中に当たることがあり、1回の失敗で全部作り直しに落とさない）
    for _attempt in range(2):
        conn = db.connect_ro(db_path)
        tables: dict = {}
        try:
            # 書き込みの有無は、この接続で前後に読む data_version で見分ける
            # （同じ接続で読んだ値は、他の接続が書き込むと変わる。新しい接続で読むと毎回同じ）
            before = conn.execute("PRAGMA data_version").fetchone()[0]
            reset = _make_timeout(conn, config.PROFILE_TIMEOUT_SEC)
            rows = conn.execute(
                "SELECT name, type FROM sqlite_master "
                "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            for name, typ in rows:
                prev = old.get(name) or {}
                # 前回と同じ中身なら、重い「値の分布」は数え直さない
                keep = (name not in want and prev
                        and not prev.get("error") and not prev.get("degraded"))
                try:
                    t = _profile_table(conn, name, reset, with_stats=not keep)
                    t["type"] = typ
                    if keep:
                        same = (prev.get("row_count") == t["row_count"]
                                and [c["name"] for c in (prev.get("columns") or [])]
                                == [c["name"] for c in t["columns"]])
                        if same:
                            t["col_stats"] = prev.get("col_stats") or {}
                        else:
                            # 行数か列が変わっている＝中身が変わった。ここだけ数え直す
                            t = _profile_table(conn, name, reset)
                            t["type"] = typ
                except sqlite3.Error as e:
                    # この1つだけ読めない（土台の表が消えて壊れたビュー等）。全体を諦めると、壊れたビューが
                    # 1つあるだけで控えが二度と更新されず、その後に取り込んだ表がいつまでも一覧に出なかった
                    # （点検 2026-11-03）。読めなかった印を付けて先へ進む（残すかは _transient_broken が決める）
                    t = _unreadable_table(typ, e)
                tables[name] = t
            # 印は、測り終えた中身と同じ時点のものを使う（書き込みが無かったと確かめる前に取る）
            key = _profile_key(db_path)
            after = conn.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.Error as e:
            # 一時的に読めない（取り込みと重なった・時間切れ）。前の控えは消さない。
            # 消すと次の人が全部作り直し（本番で45秒）になる
            print(f"[catalog] {db_path.name}: 表の一覧を更新できませんでした"
                  f"（前の控えのまま。次に読むときに測り直します）: {e}")
            return "kept" if old_doc is not None else "none"
        finally:
            conn.close()
        if after == before:
            break
        print(f"[catalog] {db_path.name}: 表の一覧を測っている間に書き込みがあったので測り直します。")
    else:
        # 2回とも書き込みと重なった。前の控えを残すが、いま触った表（want）には
        # 「数え直し」の印を付けておく。付けないと、行数も列も同じ全件入れ替え
        # （値だけ変わった）で、値の分布が次の差分更新でも持ち越されてしまう
        if old_doc is not None and want:
            for n in want:
                if n in old:
                    old[n]["degraded"] = True
            try:
                config.write_text_atomic(cache, json.dumps(old_doc, ensure_ascii=False, default=str))
            except OSError as e:
                print(f"[catalog] 控えに印を付けられませんでした: {e}")
        return "kept" if old_doc is not None else "none"
    broken = _transient_broken(tables)
    if broken:
        print(f"[catalog] {db_path.name}: 読めなかった表があるので控えは残しません: "
              f"{'、'.join(broken[:5])}")
        forget(db_path)
        return "none"
    config.PROFILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    config.write_text_atomic(cache, json.dumps(
        {"file": db_path.name, "key": key,
         "generated_at": datetime.now().isoformat(timespec="seconds"),
         "tables": tables}, ensure_ascii=False, default=str))
    _recount_done(db_path, waiting)                # 数え直した分の印を消す（測り始めに読んだ分だけ）
    return "written"


def object_names(db_path) -> set:
    """いまDBにある表とビューの「名前だけ」を読む。

    「その名前があるか」を確かめたいだけの場所で profile_db を呼ぶと、全表の
    列や件数まで作り直してしまう（本番の 700MB では1回45秒）。名前の一覧は
    sqlite_master を1回引くだけなので、一瞬で済む。
    """
    conn = db.connect_ro(Path(db_path))
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'")}
    finally:
        conn.close()


def _read_cache(cache) -> dict | None:
    """控えのファイルを読む。無い・壊れているときは None。"""
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("tables"), dict) else None


def profile_db(db_path, force: bool = False) -> dict:
    """DBを読み取り専用でプロファイリング。印（_profile_key）が一致する控えがあれば使う。

    控えはあるが印が古いときは、全部を測り直さず差分更新（_refresh_profile_locked:
    名前・列・行数は全表、重い値の分布は変わった表だけ）で直す。取り込み側が控えを
    直し忘れた場合や、WAL の書き戻しで印だけ変わった場合もこれで済む。
    差分更新が書き込みと重なって書けなかったときは、前の控え（名前・列が少し古い）で
    答え、次に読んだ人がもう一度測る。本番で45秒かかる全部の作り直しは、控えが無い
    ときと force のときだけ（ここで全部作り直すと、鍵を握る45秒の間、控えが要る全員が
    止まる）。
    作り直しは1本ずつ（同時に呼ばれたら、先の1本が作り終わるのを待って控えを読む）。
    """
    db_path = Path(db_path)
    cache = _cache_path(db_path)

    def usable(data) -> bool:
        # 印が合っていても、「数え直し待ち」の印が残っている間は最新とみなさない。
        # 取り込みの確定 → 別の人の差分更新 → 印、の順になると、控えの印は合っているのに
        # その表の値の分布だけ古い、という控えができる（印はそのあとで付く）。ここで弾かないと、
        # DB が次に変わるまで古い内訳が出続ける
        return (data is not None and data.get("key") == _profile_key(db_path)
                and not _recount_waiting(db_path))

    if not force:
        data = _read_cache(cache)
        if usable(data):
            return data

    # ここから直す。同時に何本も走らせない（待つ側は、先の1本の結果を控えから読む）
    with _profile_lock(db_path):
        if not force:
            data = _read_cache(cache)
            if usable(data):
                return data              # 待っている間に、別の1本が直し終えた
            if data is not None:
                _refresh_profile_locked(db_path, set())
                fresh = _read_cache(cache)
                if fresh is not None:
                    return fresh         # 書けた控え、または書き込みが重なって残した前の控え
        return _profile_db_locked(db_path, _profile_key(db_path), cache)


def _profile_db_locked(db_path, key: dict, cache) -> dict:
    """profile_db の本体（このDBについて1本だけ走る）。"""
    waiting = _recount_waiting(db_path)            # 全部数えるので、書けたらこの分の印は消してよい
    conn = db.connect_ro(db_path)
    try:
        # 測っている間に書き込みがあったかを、差分更新と同じ見方（同じ接続で前後に読む data_version）で見る
        before = conn.execute("PRAGMA data_version").fetchone()[0]
        reset = _make_timeout(conn, config.PROFILE_TIMEOUT_SEC)
        tables: dict = {}
        reset()
        rows = conn.execute(
            "SELECT name, type FROM sqlite_master "
            "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for name, typ in rows:
            try:
                t = _profile_table(conn, name, reset)
                t["type"] = typ
                tables[name] = t
            except sqlite3.Error as e:
                tables[name] = _unreadable_table(typ, e)
        # 印は測り終えた時点のもの（接続を開く前に取ると、読み取り専用の接続が作る
        # 空の -wal のぶん印がずれて、次の人が差分更新をもう1回やることになる）
        key = _profile_key(db_path)
        after = conn.execute("PRAGMA data_version").fetchone()[0]
    finally:
        conn.close()

    profile = {
        "file": db_path.name,
        "key": key,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "tables": tables,
    }
    # 取り込みやロックで読めなかった表が混じった控えは残さない。残すと、DBが
    # 変わるまで（mtime が動くまで）「列も行数も分からない表」がAIにも画面にも
    # 出続ける。次に呼ばれたときに作り直させる（その1回は少し重いだけで済む）
    broken = _transient_broken(tables)
    if broken:
        print(f"[catalog] {db_path.name}: 読めなかった表があるので控えは残しません: "
              f"{'、'.join(broken[:5])}")
        return profile
    if after != before:
        # 測っている間に書き込みがあった。印は書き込み後のファイルから取っているので、このまま残すと
        # 「新しい印の付いた古い中身」になり、次の取り込みまで直らない（増えた表が載らない）。
        # 今回は残さず、次に読む人に測り直させる（点検 2026-11-03）
        print(f"[catalog] {db_path.name}: 表の一覧を測っている間に書き込みがあったので控えは残しません。")
        return profile
    config.PROFILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    config.write_text_atomic(cache, json.dumps(profile, ensure_ascii=False, default=str))
    _recount_done(db_path, waiting)
    return profile


# =============================================================================
# 乖離検知・結合候補・カバレッジ
# =============================================================================

def _memo_bad_tables(memo: str, ptables, prefixes) -> list[str]:
    """まとまりメモの中の「表名のつもりで書かれた、実在しない名前」を返す。

    例文・検算・用語で使っている _missing（\\w+ で切る）はここでは使えない。
    メモは散文で、Python の \\w は日本語も語構成文字なので
    「品質__defectsは社内で見つけた不良」が丸ごと1語になり、実在する表を
    書いたメモほど誤警告が出る（実際に出した）。

    なので逆から見る。実在する表名がメモの中で占める位置を先に塗り、
    そこから外れた "__" だけを「表名のつもりで書かれた別物」として拾う。
    「人事_勤怠__*」のような、まとまり全体を指す書き方は数えない。
    """
    covered: set = set()
    for t in ptables:
        i = memo.find(t)
        while i >= 0:
            covered.update(range(i, i + len(t)))
            i = memo.find(t, i + 1)
    out = []
    for m in re.finditer(r"__", memo):
        if m.start() in covered:
            continue
        head = memo[:m.start()]
        # 「まとまり__*」「まとまり__」で終わる書き方は、まとまり全体を指す言い方
        if any(head.endswith(p) for p in prefixes) and \
                not memo[m.end():m.end() + 1].strip(" *、。」）"):
            continue
        snip = memo[max(0, m.start() - 14):m.start() + 16]
        out.append(snip.replace("\n", " ").strip())
    return out


def drift_warnings(profile: dict, meta: dict) -> list[str]:
    """メタ情報がスキーマの実体からズレている箇所を警告として返す。"""
    warns = []
    ptables = profile.get("tables", {})
    for tname, tmeta in (meta.get("tables") or {}).items():
        if tname not in ptables:
            warns.append(f"メタ情報のテーブル '{tname}' はDBに存在しません（改名/削除された可能性）。")
            continue
        pcols = {c["name"] for c in ptables[tname]["columns"]}
        for cname in ((tmeta or {}).get("columns") or {}):
            if cname not in pcols:
                warns.append(f"メタ情報の列 '{tname}.{cname}' はDBに存在しません。")
        for cname in ((tmeta or {}).get("primary_key") or []):
            if cname not in pcols:
                warns.append(f"指定された主キーの列 '{tname}.{cname}' はDBに存在しません。")
    for rel in (meta.get("relationships") or []):
        eps = []
        for end in (rel.get("from", ""), rel.get("to", "")):
            ep = parse_endpoint_cols(end, "@own")
            eps.append(ep)
            if not ep or ep[0] != "@own":
                continue  # 解けないか、db付き＝他DBなので対象外
            tname, cols = ep[1], ep[2]
            if tname in ptables:
                have = {c["name"] for c in ptables[tname]["columns"]}
                for cname in cols:
                    if cname not in have:
                        warns.append(f"結合定義の '{end}' に対応する列がありません。")
            else:
                warns.append(f"結合定義の '{end}' に対応するテーブルがありません。")
        if eps[0] and eps[1] and len(eps[0][2]) != len(eps[1][2]):
            warns.append(f"結合定義 '{rel.get('from')} → {rel.get('to')}' の列数が合っていません。")
        raw_card = rel.get("cardinality")
        if raw_card not in (None, "") and card_norm(raw_card) is None:
            # 手書きの YAML で '1:1' を引用符なしで書くと 61（六十進）に読まれる、など。
            # 黙って多対1にすると AI への説明とデータ品質の判定が変わるので知らせる
            warns.append(f"結合定義 '{rel.get('from')} → {rel.get('to')}' の多重度 '{raw_card}' は読めないため、"
                         f"多対1（{CARD_DEFAULT}）として扱っています（YAML では '1:1' のように引用符で囲んでください）。")
    # 例文・検算・用語のSQLが、存在しないテーブルを使っていないか。
    # 削除の掃除が中断された（アプリ停止・強制終了）ときの取り残しはここで見つける
    def _missing(sql: str):
        toks = set(re.findall(r"\w+", str(sql or "")))   # \w は日本語のテーブル名も拾う
        # 末尾が __ で切れたものは表名ではない（メモの「人事_勤怠__*」のような
        # まとまり全体を指す書き方が、存在しない表として挙がってしまう）
        return sorted(t for t in toks
                      if "__" in t and not t.endswith("__") and t not in ptables)
    for e in (meta.get("examples") or []):
        for t in _missing(e.get("sql")):
            warns.append(f"例文「{str(e.get('q') or '')[:30]}」が、存在しないテーブル '{t}' を使っています。")
    for c in (meta.get("checks") or []):
        used = " ".join(str(x) for x in (c.get("left"), c.get("right"), c.get("drilldown")))
        for t in _missing(used):
            warns.append(f"検算「{str(c.get('name') or '')[:30]}」が、存在しないテーブル '{t}' を使っています。")
    for term, v in (meta.get("glossary") or {}).items():
        for t in _missing((v or {}).get("sql") if isinstance(v, dict) else ""):
            warns.append(f"用語「{term}」のSQL式が、存在しないテーブル '{t}' を使っています。")
    # ユーザー定義ツールのSQLも見る。ここが抜けていたので、消した表を使うツールが
    # そのまま残り、AIに配られ続けていた
    for tool in (meta.get("tools") or []):
        for t in _missing((tool or {}).get("sql")):
            warns.append(f"ツール「{str((tool or {}).get('name') or '')[:30]}」が、"
                         f"存在しないテーブル '{t}' を使っています。")

    # まとまりのメモ。改名すると本文だけ古い名前のまま残る（_rename_in_text は
    # 「まとまり__表名」という完全な表名しか置換しないので、裸のまとまり名は残る）。
    # メモはプロンプトの最上段に無印で入るので、腐ると回答に直に効く。
    prefixes = {t.split("__", 1)[0] for t in ptables if "__" in t}
    for gname, ginfo in (meta.get("groups") or {}).items():
        memo = str((ginfo or {}).get("description") or "")
        if not any(t.startswith(str(gname) + "__") for t in ptables):
            warns.append(f"まとまり「{gname}」のメモが残っていますが、そのまとまりの表がありません。")
        for snip in _memo_bad_tables(memo, ptables, prefixes):
            warns.append(f"まとまり「{gname}」のメモの「{snip}」は、実在する表の名前ではありません。")
        for named in re.findall(r"まとまり[（(「]([^）)」]+)[）)」]", memo):
            if named not in prefixes:
                warns.append(f"まとまり「{gname}」のメモが、存在しないまとまり '{named}' を案内しています。")
    return warns


def coverage(profile: dict, meta: dict) -> dict:
    """メタ情報の充実度。カタログページの案内表示に使う。"""
    ptables = profile.get("tables", {})
    mtables = meta.get("tables") or {}
    n_tables = len(ptables)
    n_tdesc = sum(1 for t in ptables if (mtables.get(t) or {}).get("description"))
    n_cols = sum(len(t["columns"]) for t in ptables.values())
    n_cdesc = 0
    for tname, t in ptables.items():
        mcols = (mtables.get(tname) or {}).get("columns") or {}
        for c in t["columns"]:
            cm = mcols.get(c["name"]) or {}
            if cm.get("description") or cm.get("values"):
                n_cdesc += 1
    return {
        "tables": (n_tdesc, n_tables),
        "columns": (n_cdesc, n_cols),
        "relationships": len(meta.get("relationships") or []),
        "glossary": glossary_count(meta),
        "examples": len(meta.get("examples") or []),
    }


# =============================================================================
# 結合の端点表記（"table.col" / "alias.table.col" の相互変換）
# =============================================================================

def parse_endpoint(end: str, default_alias: str):
    """'table.col' または 'alias.table.col' を (alias, table, column) に解く。"""
    parts = [p.strip() for p in str(end).split(".")]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    if len(parts) == 2:
        return default_alias, parts[0], parts[1]
    return None


def parse_endpoint_cols(end: str, default_alias: str):
    """端点を (alias, table, [列, ...]) に解く。複合キーの括弧形式にも対応。

      'table.col'            → (default_alias, table, [col])
      'alias.table.col'      → (alias, table, [col])
      'table.(c1, c2)'       → (default_alias, table, [c1, c2])   ※複合キー
      'alias.table.(c1, c2)' → (alias, table, [c1, c2])
    """
    raw = str(end).strip()
    m = re.match(r"^(.+?)\.\(([^()]*)\)$", raw)
    if m:
        cols = [c.strip() for c in m.group(2).split(",") if c.strip()]
        parts = [p.strip() for p in m.group(1).split(".")]
        if not cols:
            return None
        if len(parts) == 1:
            return default_alias, parts[0], cols
        if len(parts) == 2:
            return parts[0], parts[1], cols
        return None
    p = parse_endpoint(raw, default_alias)
    return (p[0], p[1], [p[2]]) if p else None


def format_endpoint(alias: str, table: str, cols: list, own_alias: str) -> str:
    """(alias, table, 列リスト) を保存用の文字列に戻す。自DBなら alias は書かない。"""
    head = table if alias == own_alias else f"{alias}.{table}"
    if len(cols) == 1:
        return f"{head}.{cols[0]}"
    return f"{head}.({', '.join(cols)})"


def rel_pairs(rel: dict, own_alias: str):
    """関連1件を ((from側 alias, table), (to側 alias, table), [(from列, to列), ...]) に解く。

    解けない・列数が合わないときは None（乖離検知が別途知らせる）。
    単一列の関連は列ペア1つのリストになるので、呼び出し側は形を区別しなくてよい。
    """
    a = parse_endpoint_cols(rel.get("from", ""), own_alias)
    b = parse_endpoint_cols(rel.get("to", ""), own_alias)
    if not a or not b or len(a[2]) != len(b[2]):
        return None
    return (a[0], a[1]), (b[0], b[1]), list(zip(a[2], b[2]))


def node_id(alias: str, table: str) -> str:
    """テーブル（親ノード）のID。"""
    return f"{alias}.{table}"


# 列ノード（親テーブルの中に並ぶ子ノード）のID。
# テーブルIDが "alias.table" なので、列との区切りには "::" を使う。
COL_SEP = "::"


def col_node_id(alias: str, table: str, column: str) -> str:
    return f"{alias}.{table}{COL_SEP}{column}"


def edge_label(cardinality: str | None) -> str:
    """IPA表記の関連ラベル。線は列ノード同士を結ぶので、列名はラベルに出さず
    多重度だけを示す（始点側 ─ 終点側）。例: "0..* ─ 1"
    """
    tail, head = (card_norm(cardinality) or CARD_DEFAULT).split(":")
    return f"{tail} ─ {head}"


def collect_edges(entries: list[dict]) -> list[dict]:
    """キャンバス/ER図に描く結合を集める。

    entries: [{"alias": str, "profile": dict, "meta": dict}, ...]
    戻り値の各要素:
      {"id", "source", "target", "label", "kind": "fk"|"meta", "owner", "index"}
      kind="fk"   … DBに宣言されたFOREIGN KEY（削除不可）
      kind="meta" … .meta.yaml の relationships（編集・削除可。index は配列位置）
    """
    nodes = {node_id(e["alias"], t) for e in entries for t in e["profile"].get("tables", {})}

    # メタ側の端点集合（FKと重複したら FK 側を出さない）。複合キーは列ペアごとに持つ
    meta_pairs = set()
    for e in entries:
        for rel in (e["meta"].get("relationships") or []):
            pr = rel_pairs(rel, e["alias"])
            if pr:
                (fa, ftb), (ta, ttb), pairs = pr
                for fc, tc in pairs:
                    meta_pairs.add(((fa, ftb, fc), (ta, ttb, tc)))

    def valid(alias_, table_, cols_):
        """端点のテーブルがキャンバス上にあり、列もすべて実在するか。"""
        if node_id(alias_, table_) not in nodes:
            return False
        e = next((x for x in entries if x["alias"] == alias_), None)
        have = {c["name"] for c in (e["profile"]["tables"].get(table_) or {}).get("columns", [])}
        return all(c in have for c in cols_)

    edges: list[dict] = []
    for e in entries:
        alias = e["alias"]
        for tname, t in e["profile"].get("tables", {}).items():
            for fk in t.get("fks", []):
                a = (alias, tname, fk["from"])
                b = (alias, fk["table"], fk["to"])
                if (not valid(a[0], a[1], [a[2]]) or not valid(b[0], b[1], [b[2]])
                        or (a, b) in meta_pairs):
                    continue
                edges.append({
                    "id": f"fk||{a[0]}.{a[1]}.{a[2]}||{b[0]}.{b[1]}.{b[2]}",
                    "source": col_node_id(*a), "target": col_node_id(*b),
                    "from": a, "to": b,
                    "pairs": [[a[2], b[2]]],
                    "from_ref": format_endpoint(a[0], a[1], [a[2]], alias),
                    "to_ref": format_endpoint(b[0], b[1], [b[2]], alias),
                    "label": edge_label(CARD_DEFAULT), "cardinality": CARD_DEFAULT,
                    "kind": "fk", "owner": alias, "index": None,
                })
        for i, rel in enumerate(e["meta"].get("relationships") or []):
            pr = rel_pairs(rel, alias)
            if not pr:
                continue
            (fa, ftb), (ta, ttb), pairs = pr
            if (not valid(fa, ftb, [p_[0] for p_ in pairs])
                    or not valid(ta, ttb, [p_[1] for p_ in pairs])):
                continue
            card = card_norm(rel.get("cardinality")) or CARD_DEFAULT
            # 線は先頭の列ペアに係留する（複合キーでも線は1本）
            a = (fa, ftb, pairs[0][0])
            b = (ta, ttb, pairs[0][1])
            edges.append({
                "id": f"rel||{alias}||{i}",
                "source": col_node_id(*a), "target": col_node_id(*b),
                "from": a, "to": b,
                "pairs": [[fc, tc] for fc, tc in pairs],
                "from_ref": rel.get("from"), "to_ref": rel.get("to"),
                "label": edge_label(card), "cardinality": card,
                "kind": "meta", "owner": alias, "index": i,
            })
    return edges


def declared_pk(profile: dict, tname: str) -> list[str]:
    """DBが宣言している主キー（複合キーは構成順）。宣言が無ければ空リスト。"""
    t = profile.get("tables", {}).get(tname) or {}
    cols = [c for c in t.get("columns", []) if c.get("pk")]
    cols.sort(key=lambda c: c.get("pk_seq") or 0)
    return [c["name"] for c in cols]


def effective_pk(profile: dict, meta: dict, tname: str):
    """実際に主キーとして扱う列と、その出所を返す。

    戻り値: (列名リスト, "override" | "declared" | "none")
    メタの tables.<name>.primary_key があれば、DB宣言より優先する。
    主キーが宣言されていないテーブル（CSV取込など）に人が指定できるようにするため。
    """
    valid = [c["name"] for c in (profile.get("tables", {}).get(tname) or {}).get("columns", [])]
    ov = ((meta.get("tables") or {}).get(tname) or {}).get("primary_key")
    if ov:
        cols = [c for c in ov if c in valid]
        if cols:
            return cols, "override"
    d = declared_pk(profile, tname)
    return (d, "declared") if d else ([], "none")


def fk_columns(entries: list[dict], alias: str, tname: str) -> set:
    """外部キーとして扱う列（FK宣言 + メタの relationships の from 側）。"""
    out = set()
    for e in entries:
        if e["alias"] == alias:
            t = e["profile"].get("tables", {}).get(tname) or {}
            for fk in t.get("fks", []):
                out.add(fk["from"])
        for rel in (e["meta"].get("relationships") or []):
            p = parse_endpoint_cols(rel.get("from", ""), e["alias"])
            if p and p[0] == alias and p[1] == tname:
                out.update(p[2])
    return out


# --- IPA表記のノードラベル -------------------------------------------------------
#: 1DBあたりに持つ例文の上限。例文は毎回 system prompt に載るので、
#: 増えるほどテーブル定義の説明が押し出される。DB統一で1ファイルに
#: 全拠点分（現在105件）が集まるため、その全量が収まる値にしてある。
EXAMPLES_MAX = 200


def _norm_sql(sql: str) -> str:
    """比べるためだけの正規化。空白の入れ方と大小の違いを無視する。"""
    return " ".join(str(sql or "").split()).lower()


def dedupe_examples(examples: list[dict]) -> list[dict]:
    """例文から重複を落とす。

    重複は「質問文とSQLの両方が同じ」ものだけ（後勝ち）。
    質問文だけ・SQLだけの一致は重複扱いしない。DB統一後は
    「同じ質問に拠点ごとの別SQL」が正当に共存するため
    （質問文だけで束ねると、保存のたびに他拠点の例文が消える）。
    説明は任意なので、書かれているものだけを残す。上限は呼び出し側で扱う。
    """
    by_key: dict = {}
    for ex in examples or []:
        q = str(ex.get("q") or "").strip()
        sql = str(ex.get("sql") or "").strip()
        if not q or not sql:
            continue
        desc = str(ex.get("description") or "").strip()
        by_key[(q, _norm_sql(sql))] = {
            "q": q, **({"description": desc} if desc else {}), "sql": sql,
            **lock_fields(ex)}                       # ロック（確定）の印は落とさない
    return list(by_key.values())


def find_example(examples: list[dict], sql: str) -> dict | None:
    """同じSQLの例文が既にあれば返す。"""
    key = _norm_sql(sql)
    for ex in examples or []:
        if _norm_sql(ex.get("sql")) == key:
            return ex
    return None


def load_layout(meta: dict) -> dict:
    """メタからノード座標を読む。{'alias.table': (x, y)}"""
    raw = meta.get("er_layout") or {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        # 期待する形は [x, y]。辞書や文字列など形の違う項目は読み飛ばす
        # （1つ壊れているだけでER図全体が出なくなるのを避ける）
        if not isinstance(v, (list, tuple)) or len(v) < 2:
            continue
        try:
            out[str(k)] = (float(v[0]), float(v[1]))
        except (TypeError, ValueError):
            continue
    return out


def _dbmod():
    """db モジュール。循環importを避けるため使うときに読む。"""
    import db
    return db


def er_payload(path, profile: dict | None = None,
               meta: dict | None = None) -> dict:
    """自前キャンバス用に、テーブル・列・関連を素のJSONで渡す。"""
    profile = profile if profile is not None else profile_db(path)
    meta = meta if meta is not None else load_meta(path)
    alias = _dbmod().alias_for(path)
    entries = [{"alias": alias, "profile": profile, "meta": meta,
                "path": path, "editable": True}]

    layout = load_layout(meta)
    nodes = []
    for i, (tname, t) in enumerate(profile["tables"].items()):
        fks = fk_columns(entries, alias, tname)
        pk = set(effective_pk(profile, meta, tname)[0])
        nid = node_id(alias, tname)
        pos = layout.get(nid) or [40 + (i % 4) * 300, 40 + (i // 4) * 320]
        nodes.append({
            "id": nid, "alias": alias, "table": tname,
            "type": t.get("type") or "table",          # 見出しのアイコン（表／ビュー）
            "x": pos[0], "y": pos[1], "rows": t.get("row_count"),
            "columns": [{"name": c["name"], "type": c["type"],
                         "pk": c["name"] in pk, "fk": c["name"] in fks}
                        for c in t["columns"]],
        })

    # 描いていないテーブルに向かう線が混じらないよう、置いたノードで絞る
    placed = {n["id"] for n in nodes}
    edges = []
    for e in collect_edges(entries):
        if (node_id(*e["from"][:2]) not in placed
                or node_id(*e["to"][:2]) not in placed):
            continue
        owner = e.get("owner")
        edges.append({"id": e["id"], "kind": e["kind"], "label": e["label"],
                      "cardinality": e["cardinality"], "index": e.get("index"),
                      "from": list(e["from"]), "to": list(e["to"]),
                      "pairs": [list(p) for p in (e.get("pairs")
                                                  or [[e["from"][2], e["to"][2]]])],
                      "from_ref": e.get("from_ref"), "to_ref": e.get("to_ref"),
                      "owner": owner, "editable": e["kind"] == "meta"})
    return {"nodes": nodes, "edges": edges, "alias": alias}


# =============================================================================
# 関連の向きと多重度（ER図とデータ検査が共有する規則）
# =============================================================================

# 多重度は "from側:to側" の文字列。from は外部キーを持つ子、to は参照される親。
# 各側の値は 0..1 / 1 / 0..* / 1..*（下限＝相手が無くてもよいか、上限＝1つか多か）。
# 線の両端にはこの値をそのまま描く（IPA表記に合わせ矢印は使わない）。
# 旧表記（N:1 / 1:N / 1:1 / N:M）は card_norm が読み替えるので、古い meta.yaml もそのまま読める。
MULT = ("0..1", "1", "0..*", "1..*")
MULT_JA = {"1": "ちょうど1件", "0..1": "0件か1件", "0..*": "0件以上", "1..*": "1件以上"}
#: 何も指定が無いときの多重度（多対1。子は必ず1つの親を持ち、親には子が無いこともある）
CARD_DEFAULT = "0..*:1"
#: 画面で選べる組み合わせ。順不同で10通りあり、親側（to）に小さい方を置いた向きで並べる
CARD_CHOICES = ["0..*:1", "1..*:1", "0..*:0..1", "1..*:0..1",          # 多対1
                "1:1", "0..1:1", "0..1:0..1",                          # 1対1
                "0..*:0..*", "0..*:1..*", "1..*:1..*"]                 # 多対多
_CARD_LEGACY = {"N": "0..*", "M": "0..*", "*": "0..*"}


def card_norm(value) -> str | None:
    """多重度を "from側:to側" の正規形にする。旧表記は読み替え、読めなければ None。"""
    parts = [p.strip() for p in str(value or "").split(":")]
    if len(parts) != 2:
        return None
    parts = [_CARD_LEGACY.get(p, p) for p in parts]
    if not all(p in MULT for p in parts):
        return None
    return ":".join(parts)


def card_flip(card) -> str:
    """向きを入れ替えたときの多重度（両端を入れ替える）。"""
    a, b = (card_norm(card) or CARD_DEFAULT).split(":")
    return f"{b}:{a}"


def card_family(card) -> str:
    """種類の名前（多対1 / 1対1 / 多対多 / 1対多）。上限だけで決まる。"""
    f, to = (card_norm(card) or CARD_DEFAULT).split(":")
    mf, mt = f.endswith("*"), to.endswith("*")
    if mf and not mt:
        return "多対1"
    if not mf and not mt:
        return "1対1"
    return "多対多" if mf and mt else "1対多"


def card_text(card, from_table: str, to_table: str) -> str:
    """両端の意味を日本語で（AIと画面の説明に使う）。

    from側の値は「親1件につき子が何件か」、to側の値は「子1件につき親が何件か」。
    例: "0..*:1"（明細→受注）→「「受注」1件につき「明細」は0件以上。「明細」1件につき「受注」はちょうど1件」
    表名は「」で囲む（末尾が数字の表名だと「設備21件」のように読めなくなる）。
    """
    f, to = (card_norm(card) or CARD_DEFAULT).split(":")
    return (f"「{to_table}」1件につき「{from_table}」は{MULT_JA[f]}。"
            f"「{from_table}」1件につき「{to_table}」は{MULT_JA[to]}")


def _is_sole_pk(profile: dict, meta: dict, table: str, column: str) -> bool:
    """その列が、そのテーブルの主キー全体か（単独主キーか）。"""
    pk, _ = effective_pk(profile, meta, table)
    return len(pk) == 1 and pk[0] == column


def normalize_direction(a: tuple, b: tuple, cardinality: str, lookup) -> tuple:
    """関連の向きを「子（外部キー側）→ 親（主キー側）」に揃える。

    ER図はIPA表記なので矢印を描かない。見た目に向きが無いぶん、人は
    好きな方向にドラッグする。ところが from/to は単なる描画順ではなく、
    「どちらが参照している側か」を表しており、参照整合性の検査
    （親に居ない子を数える）はこの向きに依存する。逆向きに登録されると
    「入金の無い請求」を異常として数えるような、意味の反転が起きる。

    lookup(alias) は (profile, meta) を返す関数。判断できないときは触らない。

    戻り値: (from, to, cardinality)
    """
    card = card_norm(cardinality) or CARD_DEFAULT
    try:
        pa, ma = lookup(a[0])
        pb, mb = lookup(b[0])
    except Exception:
        return a, b, card
    if not (pa and pb):
        return a, b, card
    a_is_pk = _is_sole_pk(pa, ma, a[1], a[2])
    b_is_pk = _is_sole_pk(pb, mb, b[1], b[2])
    # 片方だけが主キーなら、そちらを親（to）にする
    if a_is_pk and not b_is_pk:
        # 多重度が指定されていない（既定のまま）なら、向きを直したあとも既定の多対1。
        # 既定まで反転させると "1:0..*"（子側が1・親側が多）という逆の意味で保存される
        if card_norm(cardinality) in (None, CARD_DEFAULT):
            return b, a, CARD_DEFAULT
        return b, a, card_flip(card)
    return a, b, card


def _sample_values(profile: dict, table: str, column: str) -> list:
    """プロファイルに残っている実値（あれば）。警告文に例として添える用。"""
    st = ((profile or {}).get("tables", {}).get(table) or {}).get("col_stats", {}).get(column) or {}
    vals = st.get("values") or []
    return [v[0] if isinstance(v, (list, tuple)) else v for v in vals]


def tuple_unique(path, table: str, cols: list) -> bool:
    """その表で「列の組」ごとに1行しかない（＝組として一意）か。実データで数える。

    複合キーの判定に使う。単独の列では重複していても、組で一意なら
    多対1（0..*:1）の親として成立する。数えられないときは False（安全側）。
    """
    try:
        conn = db.connect_scope([(str(path), "p")])
        try:
            _make_timeout(conn, config.LINK_CHECK_TIMEOUT_SEC)   # 大きな表で画面を止めない（間に合わなければ False＝安全側）
            q = lambda x: '"' + str(x).replace('"', '""') + '"'
            sql = (f"SELECT 1 FROM p.{q(table)} GROUP BY "
                   + ", ".join(q(c) for c in cols)
                   + " HAVING COUNT(*) > 1 LIMIT 1")
            return conn.execute(sql).fetchone() is None
        finally:
            conn.close()
    except Exception:
        return False


def _declared_unique(conn, alias: str, table: str, col: str):
    """その列に単独の UNIQUE 索引が宣言されているか。無ければ False、調べられなければ None。"""
    q = lambda s: '"' + str(s).replace('"', '""') + '"'
    try:
        for row in conn.execute(f"PRAGMA {q(alias)}.index_list({q(table)})").fetchall():
            name, uniq = row[1], row[2]
            partial = row[4] if len(row) > 4 else 0
            if not uniq or partial:            # WHERE 付きの部分索引は表全体の一意ではない
                continue
            cols = [r[2] for r in conn.execute(f"PRAGMA {q(alias)}.index_info({q(name)})").fetchall()]
            if cols == [col]:
                return True
        return False
    except sqlite3.Error:
        return None


def link_check(child: tuple, parent: tuple, lookup, path_of) -> dict:
    """この2列を関連として結んでよいかを、実データを見て判定する。

    child / parent は (alias, table, column)。normalize_direction を通した後の向き。
    lookup(alias) は (profile, meta)、path_of(alias) は DBファイルのパスを返す。

    戻り値: {"level": "ok" | "warn" | "block", "issues": [{level, title, detail}]}
      block … 結んではいけない（値が全く重ならない等）。保存しない
      warn  … 結べるが、意味を確かめてほしい（型が違う・親が一意でない等）。確認して保存
      ok    … 問題なし

    なぜ止めるかを人が読める形で必ず添える。ER図の線は「この列で JOIN してよい」という
    AIへの指示なので、実データで JOIN が成立しない線を引くと、AIが自信を持って
    間違った結合を書くようになる。
    """
    issues: list[dict] = []
    ca, ct, cc = child
    pa, pt, pc = parent

    def add(level, title, detail):
        issues.append({"level": level, "title": title, "detail": detail})

    # --- カタログ上の情報（プロファイル）で分かること ---------------------------------
    prof_c, meta_c = lookup(ca)
    prof_p, meta_p = lookup(pa)
    col_c = next((c for c in (prof_c["tables"].get(ct) or {}).get("columns", [])
                  if c["name"] == cc), {}) if prof_c else {}
    col_p = next((c for c in (prof_p["tables"].get(pt) or {}).get("columns", [])
                  if c["name"] == pc), {}) if prof_p else {}
    type_c = str(col_c.get("type") or "").upper()
    type_p = str(col_p.get("type") or "").upper()

    def kind(t):
        if any(k in t for k in ("INT",)):
            return "整数"
        if any(k in t for k in ("REAL", "FLOA", "DOUB", "NUM", "DEC")):
            return "小数"
        if any(k in t for k in ("CHAR", "TEXT", "CLOB")):
            return "文字"
        if "DATE" in t or "TIME" in t:
            return "日時"
        return t or "不明"

    if type_c and type_p and kind(type_c) != kind(type_p):
        add("warn", "型が違います",
            f"{ct}.{cc} は {type_c}（{kind(type_c)}）、{pt}.{pc} は {type_p}（{kind(type_p)}）です。"
            "SQLite は型が違っても比較できてしまいますが、たいてい別の意味の列です"
            "（例: 数値のIDと文字のコード）。本当に同じものを指すか確かめてください。")

    pk_c = set(effective_pk(prof_c, meta_c, ct)[0]) if prof_c else set()
    pk_p = set(effective_pk(prof_p, meta_p, pt)[0]) if prof_p else set()
    if cc in pk_c and pk_c == {cc} and pc in pk_p and pk_p == {pc} and (ct != pt or ca != pa):
        add("warn", "主キー同士を結んでいます",
            f"{ct}.{cc} も {pt}.{pc} もそれぞれのテーブルの主キーです。"
            "1対1の関連（同じIDを持つ2つのテーブル）なら正しいですが、"
            "「たまたま両方IDという名前」なら結ぶべきではありません。")

    # --- 実データで分かること（読み取り専用・標本・時間制限つき） ----------------------------
    # 50万行級の表を丸ごと突き合わせると、1回の検査で両方の表を何度も読むことになり、
    # 十数秒〜分単位かかって画面が止まったように見える。そこで
    #   (1) 一致率・参照率は「値の種類」の標本（先頭 LINK_CHECK_SAMPLE_ROWS 種類）で見積もる。
    #       相手の表は非相関の IN 副問い合わせで1回読むだけ（相関 EXISTS だと大きな表では
    #       自動索引が作られず、標本1件ごとに相手を全走査してしまう）。
    #       標本の一時表は CREATE TABLE AS で作り、元の列の型親和性を引き継ぐ（型無しだと
    #       INTEGER の子と TEXT の親が一致しなくなる）
    #   (2) 標本は「先頭から見つかった種類」なので偏ることがある。標本の範囲で一致が無いときは、
    #       全体に1件でもあるかを確かめてから「阻止」にする
    #   (3) 親の一意性は、DB が宣言した主キー・UNIQUE 索引があれば読まずに確定。無ければ全行で数え、
    #       時間内に終わらなければ先頭の行で概算してその旨を添える（人が画面で指定した主キーは数える）
    #   (4) 1本ごとに時間制限。途中で切れても、そこまでの判定は残して「確認しきれなかった」を添える
    S = max(100, int(config.LINK_CHECK_SAMPLE_ROWS))
    U = S * 50                                     # 一意性の概算に読む行数（既定 10万行）
    T = config.LINK_CHECK_TIMEOUT_SEC
    pk_src_p = effective_pk(prof_p, meta_p, pt)[1] if prof_p else "none"
    cs = ps = None
    matched = parent_hit = any_hit = None
    unique, unique_note, unique_partial = None, "", False
    approx = timed_out = False

    def interrupted(e) -> bool:
        return "interrupt" in str(e).lower()

    try:
        pc_path, pp_path = path_of(ca), path_of(pa)
        conn = db.connect_scope([(pc_path, "c"), (pp_path, "p")] if pc_path != pp_path
                                else [(pc_path, "c")])
        # どこで落ちても閉じる。外側の except が拾うので、finally が無いと接続が残る
        try:
            reset = _make_timeout(conn, T)
            pal = "c" if pc_path == pp_path else "p"
            q = lambda s: '"' + str(s).replace('"', '""') + '"'
            C = f'"c".{q(ct)}', q(cc)
            P = f'"{pal}".{q(pt)}', q(pc)
            try:
                # 子・親それぞれの「値の種類」の標本（元の列の型親和性を引き継ぐ）
                reset()
                conn.execute(f"CREATE TEMP TABLE lc_c AS SELECT DISTINCT {C[1]} AS v FROM {C[0]} "
                             f"WHERE {C[1]} IS NOT NULL LIMIT {S}")
                cs = [r[0] for r in conn.execute("SELECT v FROM lc_c")]
                reset()
                conn.execute(f"CREATE TEMP TABLE lc_p AS SELECT DISTINCT {P[1]} AS v FROM {P[0]} "
                             f"WHERE {P[1]} IS NOT NULL LIMIT {S}")
                ps = [r[0] for r in conn.execute("SELECT v FROM lc_p")]
                approx = len(cs) >= S or len(ps) >= S
                # 子の標本のうち親にあるもの（親は IN 副問い合わせで1回読む）
                reset()
                matched = conn.execute(
                    f"SELECT COUNT(*) FROM lc_c s WHERE s.v IN (SELECT {P[1]} FROM {P[0]})").fetchone()[0]
                if matched == 0 and approx and cs:
                    reset()
                    any_hit = conn.execute(
                        f"SELECT 1 FROM {C[0]} c0 WHERE c0.{C[1]} IN (SELECT {P[1]} FROM {P[0]}) LIMIT 1"
                    ).fetchone() is not None
                # 親の標本のうち子から参照されているもの。「status(1,2,3,9) → product_id(1〜40)」のような
                # 偶然の一致は、子の値は全部親に見つかるのに親の値はほとんど参照されない
                reset()
                parent_hit = conn.execute(
                    f"SELECT COUNT(*) FROM lc_p s WHERE s.v IN (SELECT {C[1]} FROM {C[0]})").fetchone()[0]
                # 親の一意性
                if ((pk_src_p == "declared" and pc in pk_p and pk_p == {pc})
                        or _declared_unique(conn, pal, pt, pc)):
                    unique = True
                else:
                    try:
                        reset()
                        dup = conn.execute(f"SELECT 1 FROM {P[0]} WHERE {P[1]} IS NOT NULL "
                                           f"GROUP BY {P[1]} HAVING COUNT(*) > 1 LIMIT 1").fetchone()
                        unique = dup is None
                    except sqlite3.OperationalError as e:
                        if not interrupted(e):
                            raise
                        # 全行では間に合わない。先頭 U 行で概算し、その旨を添える
                        reset()
                        dup = conn.execute(
                            f"SELECT 1 FROM (SELECT {P[1]} AS v FROM {P[0]} WHERE {P[1]} IS NOT NULL LIMIT {U}) "
                            "GROUP BY v HAVING COUNT(*) > 1 LIMIT 1").fetchone()
                        unique = dup is None
                        unique_partial = True
                        unique_note = f"（先頭 {U:,} 行で確認。全体は {T:g} 秒で確認しきれませんでした）"
            except sqlite3.OperationalError as e:
                if not interrupted(e):
                    raise
                timed_out = True                   # ここまでの判定は残す
        finally:
            conn.close()

        n_c, n_p = len(cs or []), len(ps or [])
        note = f"（値の種類が多いため、先頭 {S:,} 種類の標本で見積もり）" if approx else ""
        if matched is not None and n_c and n_p:
            if matched == 0 and any_hit is not True:
                if not approx or any_hit is False:
                    add("block", "値が1件も一致しません",
                        f"{ct}.{cc} の値（{n_c:,} 種類）は、{pt}.{pc} の値（{n_p:,} 種類）のどれとも一致しません{note}。"
                        "この2列で JOIN しても結果は必ず0行になります。別の意味の列です。")
                else:
                    add("warn", "標本の値が親に見つかりません",
                        f"{ct}.{cc} の先頭 {n_c:,} 種類の値は {pt}.{pc} に1つもありません{note}。"
                        "全体に一致があるかは確認しきれませんでした。列の取り違えの可能性があります。")
            elif matched == 0:
                add("warn", "一致しない値が多すぎます",
                    f"{ct}.{cc} の先頭 {n_c:,} 種類の値はどれも {pt}.{pc} に無く、全体でも一致はわずかです{note}。"
                    "外部キーなら親に無い値はごく少数のはずです。列の取り違えの可能性があります。")
            else:
                miss = n_c - matched
                rate = miss / n_c * 100
                if rate >= 30:
                    add("warn", "一致しない値が多すぎます",
                        f"{ct}.{cc} の値 {n_c:,} 種類のうち {miss:,} 種類（{rate:.0f}%）が {pt}.{pc} に存在しません{note}。"
                        "外部キーなら親に無い値はごく少数のはずです。列の取り違えの可能性があります。")
                elif miss:
                    add("info", "親に無い値があります",
                        f"{ct}.{cc} の値 {miss:,} 種類（{rate:.1f}%）が {pt}.{pc} に存在しません{note}"
                        "（未登録・削除済みの参照。数が少なければ通常の範囲です）。")
                # 子の値の種類が極端に少なく、親のごく一部にしか当たらない → 区分値とIDの偶然の一致
                if parent_hit is not None and n_p >= 10 and n_c <= 10 and parent_hit / n_p < 0.5:
                    add("warn", "区分値とIDを結んでいる可能性があります",
                        f"{ct}.{cc} は値の種類が {n_c} 種類しかなく"
                        f"（{', '.join(str(v) for v in cs[:6])} など）、"
                        f"{pt}.{pc} の {n_p:,} 種類のうち {parent_hit} 種類にしか当たりません。"
                        "ステータスや区分のような「コード値」の列を、番号がたまたま重なるIDの列に"
                        "結ぼうとしていませんか。")
        if unique is False:
            add("warn", "参照先（1側）の値が一意ではありません",
                f"{pt}.{pc} に同じ値の行があります{unique_note}。"
                "「1側」は本来ユニークです。重複したまま JOIN すると行が増えて集計が膨らみます。"
                "多重度を多対多（0..*:0..*）にするか、参照先を主キー列に変えてください。")
        elif unique_partial:
            add("info", "参照先の一意性は先頭の行だけ確認しました",
                f"{pt}.{pc} は先頭 {U:,} 行では重複がありませんが、全体は {T:g} 秒で確認しきれませんでした。")
        if timed_out:
            add("warn", "実データの確認が時間内に終わりませんでした",
                f"表が大きく、{T:g} 秒で確認しきれなかった項目があります。"
                "ここまでの判定と列の意味を確かめたうえで登録してください（登録後、データ品質の検査で親に無い値を数えられます）。")
    except Exception as e:
        # 確認できなかったときは「問題なし」にしない（警告にして、人に確かめてもらう）。
        # 情報どまりだと level が ok のまま通り、値が1件も一致しない線でも黙って登録できてしまう
        # （取り込み中で database is locked のときに実際に起きる）
        add("warn", "実データでの確認ができませんでした",
            f"{str(e)[:120]}\n"
            "取り込みや「結合を探す」と重なった可能性があります。少し待ってから引き直すと確認できます。"
            "この線で本当に JOIN できるかは確認できていません。")

    level = "ok"
    if any(i["level"] == "block" for i in issues):
        level = "block"
    elif any(i["level"] == "warn" for i in issues):
        level = "warn"
    return {"level": level, "issues": issues}


# =============================================================================
# 結合を探す（全表の全列を実データで調べ、候補と多重度の推定を保存する）
#
# 「結合候補」は列名からの推測だったが、取り込んだ表には主キーの宣言も英語の列名規約も無く、
# 本番では候補が出なかった。表の定義が変わらなければ候補は変わらないので、管理者が押したときに
# 全列を調べて保存し、以後は保存した候補を出す。表が増えたら、増えた表に関わる組だけ調べ直す。
#
#   列ごとに1回: 型・値の種類の標本・一意か（宣言か実データ）・空欄の有無
#   組の絞り込み: 親になれるのは一意な列。型が合い、標本どうしが少しでも重なる組だけ残す
#   実データで確認: 子の標本を親の列全体に引く（線の検査と同じ道具）。9割以上一致で候補
#   多重度の推定: 親側は 1（子に空欄があれば 0..1）。子側は親の参照率が 95% 以上なら 1..*、
#                 それ以外は 0..*。子の列まで一意なら 1:1 系
#   どのクエリも LINK_CHECK_TIMEOUT_SEC の上限つき。間に合わない列・組は飛ばす
# =============================================================================
_discover_lock = threading.Lock()
_discover_state: dict = {"running": False, "phase": "", "done": 0, "total": 0,
                         "started_at": None, "finished_at": None, "error": None, "message": ""}


def _tbl_suffix(name: str) -> str:
    return name.split("__", 1)[1] if "__" in name else name


def _tbl_group(name: str) -> str:
    return name.split("__", 1)[0] if "__" in name else ""


def table_fingerprints(profile: dict) -> dict:
    """表ごとの定義の指紋（列名と型）。行数は含めない（データが変わっても定義は同じ）。"""
    import hashlib
    out = {}
    for tname, tb in (profile.get("tables") or {}).items():
        sig = "|".join(f"{c['name']}:{c.get('type') or ''}" for c in tb.get("columns", []))
        out[tname] = hashlib.sha1(sig.encode("utf-8")).hexdigest()[:12]
    return out


def load_join_candidates(path) -> dict | None:
    p = config.JOIN_CANDIDATES_FILE
    if not p.exists():
        return None
    data = _read_json(p)
    if not isinstance(data, dict) or data.get("db") != Path(path).name:
        return None
    return data


def _existing_pairs(profile: dict, meta: dict) -> set:
    """登録済みの関連（列ペアごと）と FK 宣言を、小文字の (from, to) で。"""
    out = set()
    for rel in (meta.get("relationships") or []):
        pr = rel_pairs(rel, "@own")
        if pr:
            (fa, ftb), (ta, ttb), pairs = pr
            for fc, tc in pairs:
                out.add((f"{ftb}.{fc}".lower(), f"{ttb}.{tc}".lower()))
        else:
            out.add((str(rel.get("from", "")).lower(), str(rel.get("to", "")).lower()))
    for tname, tb in (profile.get("tables") or {}).items():
        for fk in tb.get("fks", []):
            out.add((f"{tname}.{fk['from']}".lower(), f"{fk['table']}.{fk['to']}".lower()))
    return out


def join_candidates_status(path, profile: dict) -> dict:
    """保存した候補の状態と、定義が変わった表（新しい・変わった・消えた）。"""
    saved = load_join_candidates(path)
    now = table_fingerprints(profile)
    if not saved:
        return {"exists": False, "computed_at": None, "seconds": None, "count": 0,
                "new": sorted(now), "changed": [], "removed": [], "running": _discover_state["running"]}
    old = saved.get("fingerprints") or {}
    return {"exists": True, "computed_at": saved.get("computed_at"), "seconds": saved.get("seconds"),
            "count": len(saved.get("candidates") or []),
            "new": sorted(x for x in now if x not in old),
            "changed": sorted(x for x in now if x in old and old[x] != now[x]),
            "removed": sorted(x for x in old if x not in now),
            "running": _discover_state["running"]}


def saved_join_suggestions(path, profile: dict, meta: dict) -> list[dict] | None:
    """保存した候補を、いまの定義と登録済みの関連で絞って返す。保存が無ければ None（従来の推測に任せる）。"""
    saved = load_join_candidates(path)
    if not saved:
        return None
    now = table_fingerprints(profile)
    old = saved.get("fingerprints") or {}
    existing = {frozenset(p) for p in _existing_pairs(profile, meta)}   # 向きを問わない（登録時に反転することがある）
    out = []
    for c in saved.get("candidates") or []:
        ft, tt = (c.get("tables") or [None, None])[:2]
        if ft not in now or tt not in now or old.get(ft) != now[ft] or old.get(tt) != now[tt]:
            continue                                  # 定義が変わった表の候補は出さない（探し直す）
        if frozenset((str(c.get("from", "")).lower(), str(c.get("to", "")).lower())) in existing:
            continue
        out.append({"from": c["from"], "to": c["to"], "cardinality": card_norm(c.get("cardinality")) or CARD_DEFAULT,
                    "reason": c.get("reason", "")})
    return out


def rename_join_candidates(path, old: str, new: str) -> int:
    """表の改名に合わせて、保存した候補・列の記録・定義の指紋の表名を付け替える。付け替えた候補の数を返す。

    改名しても列と型は同じなので指紋は変わらず、探し直さずに済む（まとまりの改名も表ごとにここを通る）。
    """
    saved = load_join_candidates(path)
    if not saved:
        return 0

    def fix(ref):
        tb, _, col = str(ref or "").partition(".")
        return f"{new}.{col}" if tb == old else ref

    n = 0
    for c in saved.get("candidates") or []:
        if old in (c.get("tables") or []):
            c["from"], c["to"] = fix(c.get("from")), fix(c.get("to"))
            c["tables"] = [new if x == old else x for x in (c.get("tables") or [])]
            n += 1
    saved["columns"] = {fix(k): v for k, v in (saved.get("columns") or {}).items()}
    fp = saved.get("fingerprints") or {}
    if old in fp:
        fp[new] = fp.pop(old)
    _write_json(config.JOIN_CANDIDATES_FILE, saved)
    return n


def drop_join_candidates(path, table: str) -> int:
    """消えた表に関わる候補・列の記録・指紋を落とす。落とした候補の数を返す。

    残すと、同じ名前で取り込み直したときに「実データを見て作ったはずの候補」が
    中身を確かめずに復活する（列の意味が変わっていても線が出る）。
    """
    saved = load_join_candidates(path)
    if not saved:
        return 0
    keep, dropped = [], 0
    for c in saved.get("candidates") or []:
        if table in (c.get("tables") or []):
            dropped += 1
            continue
        keep.append(c)
    saved["candidates"] = keep
    saved["columns"] = {k: v for k, v in (saved.get("columns") or {}).items()
                        if str(k).partition(".")[0] != table}
    (saved.get("fingerprints") or {}).pop(table, None)
    _write_json(config.JOIN_CANDIDATES_FILE, saved)
    return dropped


def _col_kind(ctype: str) -> str | None:
    t = str(ctype or "").upper()
    if "INT" in t:
        return "INTEGER"
    if any(k in t for k in ("CHAR", "TEXT", "CLOB")):
        return "TEXT"
    return None


def discover_joins(path, profile: dict, meta: dict, tables: list | None = None, progress=None) -> dict:
    """全表の全列を実データで調べ、結合の候補と多重度の推定を保存して返す。

    tables を渡すと、その表に関わる組だけを調べ直し、他の候補は保存済みのものを引き継ぐ。
    progress(phase, done, total) を呼びながら進む。戻りは保存した内容（候補の一覧つき）。

    絞り込みの規則（偶然の一致を候補にしないため）:
      ・親になれるのは値が一意な列。値の種類が標本（JOIN_PARENT_SAMPLE_ROWS）を超える大きな親は、
        標本の重なりで絞らず全種類を索引つきの一時表に持って直接引く（偏った参照を見逃さない）
      ・連番の主キーどうし（1..N が両方にある）は結ばない
      ・整数の親は、子の値の種類が 1,000 未満なら親の参照率が半分以上のときだけ
        （月・数量のような小さな整数が連番のキーに収まるだけの組を除く）
      ・型が違う組（文字と整数）も、値が一致すれば候補にする（SQLite の比較は型を揃える）
      ・相手が複数なら同じまとまりの相手だけ。それでも4つ以上なら曖昧として出さない
    """
    S = max(100, int(config.LINK_CHECK_SAMPLE_ROWS))
    PS = max(S, int(config.JOIN_PARENT_SAMPLE_ROWS))
    U = S * 50                                     # 一意性の先頭確認に読む行数（既定 10万行）
    T = config.LINK_CHECK_TIMEOUT_SEC
    started = time.time()
    saved = load_join_candidates(path) or {}
    saved_cols = saved.get("columns") or {}
    subset = set(tables or [])
    ptables = profile.get("tables") or {}

    def skip_error(e) -> bool:
        """その列・組を飛ばしてよい失敗か。

        時間切れ（interrupted）・取り込みと重なった locked のほか、
        「no such table」も飛ばす（探している最中に別のタブで表が改名・削除された）。
        これを飛ばさないと、1表の改名で数分ぶんの調べが全部無駄になる。
        """
        s = str(e).lower()
        return "interrupt" in s or "locked" in s or "no such table" in s

    def tell(phase, done, total):
        if progress:
            progress(phase, done, total)

    q = lambda s: '"' + str(s).replace('"', '""') + '"'
    cols: list[dict] = []
    skipped_timeout = 0
    conn = db.connect_scope([(str(path), "c")])
    try:
        conn.execute("PRAGMA busy_timeout = 30000")   # 取り込みのコミットと重なっても待つ（connect_ro と同じ 30 秒）
        reset = _make_timeout(conn, T)
        temp_names: dict = {}                          # (種別, 表, 列) → 一時表の名前。連番なので衝突しない

        def temp_name(c, prefix):
            key = (prefix, c["table"], c["col"])
            if key not in temp_names:
                temp_names[key] = f"{prefix}{len(temp_names)}"
            return temp_names[key]

        # --- 列ごとの調べ ------------------------------------------------------------
        todo = [(tn, c) for tn, tb in ptables.items() if (tb.get("row_count") or 0) > 0
                for c in tb.get("columns", []) if _col_kind(c.get("type"))]
        tell("列の調べ", 0, len(todo))
        for i, (tn, c) in enumerate(todo, 1):
            cn = c["name"]
            kind = _col_kind(c.get("type"))
            key = f"{tn}.{cn}"
            info = {"table": tn, "col": cn, "kind": kind, "n": 0, "capped": False, "unique": None,
                    "has_null": None, "sample": [], "pset": None, "pfull": None, "is_pk": False}
            try:
                rows_t = int(ptables[tn].get("row_count") or 0)
                stat = (ptables[tn].get("col_stats") or {}).get(cn) or {}
                if isinstance(stat.get("values"), list):
                    # 値の種類が少ない列（20以下）は表の一覧の控えに値が載っているので、表を読まない
                    raw = [v[0] if isinstance(v, (list, tuple)) else v for v in stat["values"]]
                    sample = [v for v in raw if v is not None]
                    info["has_null"] = any(v is None for v in raw)
                else:
                    reset()
                    sample = [r[0] for r in conn.execute(
                        f'SELECT DISTINCT {q(cn)} FROM "c".{q(tn)} WHERE {q(cn)} IS NOT NULL LIMIT {S}')]
                info["n"], info["capped"] = len(sample), len(sample) >= S
                info["sample"] = sample
                if info["n"] < 5 or any(len(str(v)) > 100 for v in sample[:50]):
                    cols.append(info)      # 値が少なすぎる・長い文章の列は結合の相手にしない
                    tell("列の調べ", i, len(todo))
                    continue
                pk_cols, pk_src = effective_pk(profile, meta, tn)
                info["is_pk"] = pk_src in ("declared", "override") and pk_cols == [cn]
                prev = saved_cols.get(key) if (subset and tn not in subset) else None
                if prev and prev.get("unique") is not None:
                    info["unique"], info["has_null"] = prev["unique"], prev.get("has_null")
                else:
                    if info["is_pk"]:
                        # 人が指定した主キーは重複していることがある。宣言だけ読まずに確定する
                        info["unique"] = True if pk_src == "declared" else None
                    if info["unique"] is None and _declared_unique(conn, "c", tn, cn):
                        info["unique"] = True
                    if info["unique"] is None and not info["capped"] and info["n"] * 2 < rows_t:
                        info["unique"] = False     # 値の種類が行数の半分未満＝必ず重複がある（読まずに確定）
                    if info["unique"] is None:
                        # まず先頭 U 行で重複を探す（大半の列はここで「一意でない」と確定し、全行の並べ替えを避ける）
                        reset()
                        dup = conn.execute(
                            f'SELECT 1 FROM (SELECT {q(cn)} AS v FROM "c".{q(tn)} WHERE {q(cn)} IS NOT NULL LIMIT {U}) '
                            'GROUP BY v HAVING COUNT(*) > 1 LIMIT 1').fetchone()
                        if dup is not None or rows_t <= U:
                            info["unique"] = dup is None
                        else:
                            reset()
                            dup = conn.execute(f'SELECT 1 FROM "c".{q(tn)} WHERE {q(cn)} IS NOT NULL '
                                               f'GROUP BY {q(cn)} HAVING COUNT(*) > 1 LIMIT 1').fetchone()
                            info["unique"] = dup is None
                    # 空欄の有無は、候補になりそうな組でだけ調べる（後段）
                if info["unique"]:
                    reset()
                    info["pset"] = {str(r[0]) for r in conn.execute(
                        f'SELECT DISTINCT {q(cn)} FROM "c".{q(tn)} WHERE {q(cn)} IS NOT NULL LIMIT {PS}')}
                    if len(info["pset"]) >= PS:
                        # 値の種類が標本を超える大きな親。標本の重なりでは偏った参照（新しい親だけを参照する
                        # 明細など）を見逃すので、全種類を索引つきの一時表に持ち、組の絞り込みを飛ばして直接引く
                        name = temp_name(info, "jpf")
                        reset()
                        conn.execute(f'CREATE TEMP TABLE {name} AS SELECT DISTINCT {q(cn)} AS v '
                                     f'FROM "c".{q(tn)} WHERE {q(cn)} IS NOT NULL')
                        reset()
                        conn.execute(f'CREATE INDEX {name}_i ON {name}(v)')
                        info["pfull"] = name
            except sqlite3.OperationalError as e:
                if not skip_error(e):
                    raise
                skipped_timeout += 1           # 時間内に調べきれなかった分は、分かったところまでで使う
            cols.append(info)
            tell("列の調べ", i, len(todo))

        # --- 組の絞り込み ----------------------------------------------------------------
        parents = [c for c in cols if c["unique"] and c["pset"] and c["n"] >= 5]
        pairs = []
        for ch in cols:
            if ch["n"] < 5:
                continue
            csam = {str(v) for v in ch["sample"]}
            for pa in parents:
                if pa["table"] == ch["table"]:
                    continue
                if _tbl_suffix(pa["table"]) == _tbl_suffix(ch["table"]):
                    continue                   # まとまり違いの同型表（兄弟）は結ばない
                if ch["is_pk"] and pa["is_pk"] and ch["kind"] == "INTEGER" and pa["kind"] == "INTEGER":
                    continue                   # 連番の主キーどうし（1..N が両方にある）は偶然の一致。結合ではない
                if subset and ch["table"] not in subset and pa["table"] not in subset:
                    continue                   # 調べ直す表に関わらない組は保存済みを引き継ぐ
                if (pa["kind"] == "INTEGER" and ch["n"] < 1000 and ch["n"] < 0.5 * min(pa["n"], S)
                        and not (ch["col"].lower() == pa["col"].lower() and ch["col"].lower() not in ("id", "no", "code"))):
                    continue                   # 参照率が5割に届き得ない（後段の規則で必ず落ちる）ので SQL を出さない
                if pa["pfull"]:
                    ov = -1.0                  # 大きな親は標本で絞らず実データで直接引く（索引つきなので速い）
                else:
                    ov = len(csam & pa["pset"]) / len(csam)
                    if ov == 0:
                        continue
                pairs.append((ov, ch, pa))
        pairs.sort(key=lambda x: -x[0])

        # --- 実データで確認・多重度の推定 ---------------------------------------------------
        tell("組の確認", 0, len(pairs))
        found: dict = {}                       # 子の列 → [候補]
        temp_made: set = set()

        def temp_of(c, prefix):
            """標本の一時表。読んであった標本を入れるだけで表は読み直さない。列の型を宣言して比較の型を揃える。"""
            name = temp_name(c, prefix)
            if name not in temp_made:
                conn.execute(f"CREATE TEMP TABLE {name} (v {c['kind']})")
                # 一時表への INSERT だけを1つのトランザクションにまとめる（本番 DB は読まないので
                # 共有ロックは掛からない。autocommit のまま1行ずつ入れると遅い）
                conn.execute("BEGIN")
                conn.executemany(f"INSERT INTO {name} VALUES (?)", [(v,) for v in c["sample"]])
                conn.execute("COMMIT")
                temp_made.add(name)
            return name

        def full_of(c):
            """子の列の全種類（索引つき）。参照率の計算で親の標本を引くのに使う（組ごとに子の表を読み直さない）。"""
            if c["pfull"]:
                return c["pfull"]
            name = temp_name(c, "jcf")
            if name not in temp_made:
                reset()
                conn.execute(f'CREATE TEMP TABLE {name} AS SELECT DISTINCT {q(c["col"])} AS v '
                             f'FROM "c".{q(c["table"])} WHERE {q(c["col"])} IS NOT NULL')
                reset()
                conn.execute(f"CREATE INDEX {name}_i ON {name}(v)")
                temp_made.add(name)
            return name

        for i, (ov, ch, pa) in enumerate(pairs, 1):
            try:
                tc = temp_of(ch, "jc")
                src = (f"SELECT v FROM {pa['pfull']}" if pa["pfull"]
                       else f'SELECT {q(pa["col"])} FROM "c".{q(pa["table"])}')
                # 型が違う組は、引く側を相手の型に合わせる（そのままだと索引が使えず、相手を毎回全走査して
                # 1組 100ms 近くかかる。合わせれば 0.1ms）
                sv = "s.v" if ch["kind"] == pa["kind"] else f"CAST(s.v AS {pa['kind']})"
                sc = "s.v" if ch["kind"] == pa["kind"] else f"CAST(s.v AS {ch['kind']})"
                if pa["pfull"]:
                    # 大きな親は組を絞っていない（全列と組む）ので、まず先頭100種類だけ引く。
                    # 半分も親に無ければ9割一致はあり得ないので、ここで落とす
                    reset()
                    pre = conn.execute(
                        f"SELECT COUNT(*) FROM (SELECT v FROM {tc} LIMIT 100) s WHERE {sv} IN ({src})").fetchone()[0]
                    if pre < 50:
                        tell("組の確認", i, len(pairs))
                        continue
                reset()
                matched = conn.execute(f"SELECT COUNT(*) FROM {tc} s WHERE {sv} IN ({src})").fetchone()[0]
                rate = matched / ch["n"]
                # 同じ列名は手がかりにするが、id のような汎用の名前は数えない
                same_name = ch["col"].lower() == pa["col"].lower() and ch["col"].lower() not in ("id", "no", "code")
                if rate < 0.9 and not (same_name and rate >= 0.5):
                    tell("組の確認", i, len(pairs))
                    continue
                tp = temp_of(pa, "jp")
                src_c = full_of(ch)
                reset()
                hit = conn.execute(f"SELECT COUNT(*) FROM {tp} s WHERE {sc} IN (SELECT v FROM {src_c})").fetchone()[0]
                n_p = min(pa["n"], S)
                cov = hit / n_p if n_p else 0.0
                if ch["has_null"] is None:         # 空欄の有無は候補になりそうな組でだけ調べる
                    reset()
                    ch["has_null"] = conn.execute(
                        f'SELECT 1 FROM "c".{q(ch["table"])} WHERE {q(ch["col"])} IS NULL LIMIT 1').fetchone() is not None
                if ch["n"] <= 10 and n_p >= 10 and cov < 0.5:
                    tell("組の確認", i, len(pairs))
                    continue                   # 区分値と ID の偶然の一致
                if pa["kind"] == "INTEGER" and ch["n"] < 1000 and cov < 0.5 and not same_name:
                    tell("組の確認", i, len(pairs))
                    continue                   # 月・数量のような小さな整数が、連番のキーの一部にたまたま収まるだけ
                to_end = "0..1" if ch["has_null"] else "1"
                if ch["unique"]:
                    from_end = "1" if cov >= 0.95 else "0..1"
                else:
                    from_end = "1..*" if cov >= 0.95 else "0..*"
                card = f"{from_end}:{to_end}"
                if card not in CARD_CHOICES:       # 例: 子が一意で空欄あり → "1:0..1"。画面で選べる向きに寄せる
                    card = card_flip(card) if card_flip(card) in CARD_CHOICES else "0..1:0..1"
                reason = (f"値の一致 {rate * 100:.0f}%（標本 {ch['n']:,} 種類）・親の参照率 {cov * 100:.0f}%"
                          + ("・同じ列名" if same_name else "")
                          + (f"・型が違う（{ch['kind']}→{pa['kind']}）" if ch["kind"] != pa["kind"] else ""))
                found.setdefault(f"{ch['table']}.{ch['col']}", []).append({
                    "from": f"{ch['table']}.{ch['col']}", "to": f"{pa['table']}.{pa['col']}",
                    "tables": [ch["table"], pa["table"]], "cardinality": card,
                    "match": round(rate, 3), "coverage": round(cov, 3), "reason": reason,
                    "_frompk": bool(ch.get("is_pk"))})
            except sqlite3.OperationalError as e:
                if not skip_error(e):
                    raise
                skipped_timeout += 1
            tell("組の確認", i, len(pairs))
    finally:
        conn.close()

    # 相手が複数あるとき: 同じまとまりの相手だけ。それでも4つ以上なら曖昧。まとまりに無ければ1つに絞れるときだけ
    # （日付列が全拠点のカレンダーに一致する、など「どれと繋ぐべきか」を機械では決められないものは出さない）
    cands = []
    for key, lst in found.items():
        # 同じ相手の表に複数の列で当たるときは、一致率・参照率・同じ列名の順で1本に絞る
        best: dict = {}
        for x in sorted(lst, key=lambda x: (-x["match"], -x["coverage"], "同じ列名" not in x["reason"])):
            best.setdefault(x["tables"][1], x)
        lst = list(best.values())
        same = [x for x in lst if _tbl_group(x["tables"][1]) == _tbl_group(x["tables"][0])]
        if len(same) > 3:
            continue
        pick = same or (lst if len(lst) == 1 else [])
        cands.extend(pick)
    # 両方が一意で双方向に一致した組（1対1）は1本にする。外部キーを持つ側（主キーでない列）を子にする
    seen_pairs = set()
    uniq = []
    for c in sorted(cands, key=lambda x: (-x["match"], x.get("_frompk", False), x["from"])):
        k = frozenset((c["from"].lower(), c["to"].lower()))
        if k in seen_pairs:
            continue
        seen_pairs.add(k)
        c.pop("_frompk", None)
        uniq.append(c)
    # 調べ直した表に関わらない候補は保存済みから引き継ぐ
    if subset:
        keep = [c for c in (saved.get("candidates") or [])
                if not (set(c.get("tables") or []) & subset)
                and all(x in ptables for x in (c.get("tables") or []))]
        uniq = keep + uniq
    columns = {k: v for k, v in saved_cols.items() if k.split(".", 1)[0] in ptables}
    for c in cols:
        columns[f"{c['table']}.{c['col']}"] = {"kind": c["kind"], "n": c["n"], "capped": c["capped"],
                                               "unique": c["unique"], "has_null": c["has_null"]}
    out = {"db": Path(path).name, "computed_at": datetime.now().isoformat(timespec="seconds"),
           "seconds": round(time.time() - started, 1), "fingerprints": table_fingerprints(profile),
           "scope": sorted(subset) if subset else "all", "skipped_timeout": skipped_timeout,
           "columns": columns, "candidates": uniq}
    # 書く直前に、いまの表の名前をもう一度確かめる。探している間（数分）に改名や削除が
    # あると、古い名前で作った候補が、改名で付け替えた保存を上書きしてしまう
    try:
        conn2 = db.connect_ro(path)
        try:
            now_tables = {r[0] for r in conn2.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        finally:
            conn2.close()
        gone = [c for c in out["candidates"]
                if not all(t in now_tables for t in (c.get("tables") or []))]
        if gone:
            print(f"[joins] 探している間に無くなった表の候補 {len(gone)} 件は保存しません。")
        out["candidates"] = [c for c in out["candidates"] if c not in gone]
        out["columns"] = {k: v for k, v in out["columns"].items()
                          if str(k).partition(".")[0] in now_tables}
        out["fingerprints"] = {k: v for k, v in (out["fingerprints"] or {}).items()
                               if k in now_tables}
    except sqlite3.Error:
        pass                          # 確かめられなければ、これまでどおり書く
    _write_json(config.JOIN_CANDIDATES_FILE, out)
    return out


def start_discover(path, profile: dict, meta: dict, tables: list | None) -> bool:
    """裏のスレッドで discover_joins を回す。動いていれば False。"""
    with _discover_lock:
        if _discover_state["running"]:
            return False
        _discover_state.update({"running": True, "phase": "準備", "done": 0, "total": 0,
                                "started_at": datetime.now().isoformat(timespec="seconds"),
                                "finished_at": None, "error": None, "message": ""})

    def progress(phase, done, total):
        _discover_state.update({"phase": phase, "done": done, "total": total})

    def run():
        try:
            res = discover_joins(path, profile, meta, tables, progress)
            _discover_state["message"] = (f"候補 {len(res['candidates'])} 件（{res['seconds']} 秒"
                                          + (f"・時間内に調べきれなかった列や組 {res['skipped_timeout']}" if res.get("skipped_timeout") else "")
                                          + "）")
        except Exception as e:
            _discover_state["error"] = f"{e}"
            print(f"[joins] 結合を探す処理でエラー: {e}")
        finally:
            _discover_state.update({"running": False, "finished_at": datetime.now().isoformat(timespec="seconds")})

    threading.Thread(target=run, name="aiagent-join-discover", daemon=True).start()
    return True



def child_parent(entries: list[dict], edge: dict) -> tuple:
    """この関連の (子, 親)。参照整合性の検査はこの向きでしか意味を持たない。

    保存済みの from/to を鵜呑みにせず、主キーがどちら側にあるかで決め直す。
    手で書いた .meta.yaml が逆向きでも、検査は正しい向きで走る。
    """
    frm, to = tuple(edge["from"]), tuple(edge["to"])
    by_alias = {e["alias"]: e for e in entries}

    def sole_pk(ep):
        e = by_alias.get(ep[0])
        if not e:
            return None
        return _is_sole_pk(e["profile"], e.get("meta") or {}, ep[1], ep[2])

    f_pk, t_pk = sole_pk(frm), sole_pk(to)
    if f_pk and not t_pk:
        return to, frm            # from が親だった。入れ替える
    return frm, to


def child_parent_cols(entries: list[dict], edge: dict) -> tuple:
    """この関連の (子, 親) を、複合キーの列の並びごと返す。

    形は ((alias, table, [列, ...]), (alias, table, [列, ...]))。単一列の関連も同じ形。
    参照整合性は全列の組で見ないと意味が変わる（先頭の列だけ一致する行を「親に居る」と
    数えてしまい、孤立が 0 件に見える）。child_parent と同じ向きに揃えて返す。
    """
    frm, to = child_parent(entries, edge)
    pairs = [tuple(p) for p in (edge.get("pairs")
                                or [[edge["from"][2], edge["to"][2]]])]
    if frm == tuple(edge["from"]):
        ccols, pcols = [p[0] for p in pairs], [p[1] for p in pairs]
    else:                                     # 向きが入れ替わったので列も入れ替える
        ccols, pcols = [p[1] for p in pairs], [p[0] for p in pairs]
    return (frm[0], frm[1], ccols), (to[0], to[1], pcols)


# =============================================================================
# LLM用テキスト生成（プロンプト＝カタログの直列化）
# =============================================================================

def _fmt_value_list(values, col_meta_values: dict) -> str:
    """実値一覧を '1=受付(120), 2=出荷済(300)' 形式で。メタのコード値辞書で意味を補完。"""
    parts = []
    for v, n in values:
        key = "" if v is None else str(v)
        label = (col_meta_values or {}).get(key)
        disp = "NULL" if v is None else str(v)
        if label:
            disp += f"={label}"
        parts.append(f"{disp}({n})")
    return ", ".join(parts)


def table_text(alias: str, tname: str, profile: dict, meta: dict, full: bool) -> str:
    """1テーブル分の説明テキスト。full=False なら1行要約のみ。

    表の名前に「DB名.」は付けない。このアプリのDBは常に1つで、
    AIにその名前を教えると、回答やSQLにまでDB名が出てくる
    （画面ではDBという概念を見せていないので、利用者には意味不明になる）。
    """
    t = profile["tables"].get(tname)
    if t is None:
        return f"- {tname} : (プロファイル未取得)"
    tmeta = ((meta.get("tables") or {}).get(tname)) or {}
    desc = (tmeta.get("description") or "").strip()
    draft = "（AI推測・未確認）" if tmeta.get("ai_draft") else ""
    rc = t.get("row_count")
    rc_s = f"{rc:,}行" if rc is not None else "行数不明"
    if t.get("error"):
        # 読めなかった表・壊れたビュー（土台の表が消えた等）。列が無いまま載せると AI が普通に使おうとして
        # SQL が落ちるので、読めないことを先に書く
        rc_s = f"いま読めません: {str(t['error'])[:80]}"
    head = f"{tname}（{rc_s}）"
    if not full:
        line = f"- {head}" + (f" : {desc}{draft}" if desc else "")
        terms = list(table_glossary(meta, tname))
        # 用語があることだけ知らせる。定義は describe_table で取りに行かせる
        return line + (f" / 業務用語: {', '.join(terms)}" if terms else "")

    lines = [f"### {head}"]
    if desc:
        lines.append(f"{desc}{draft}")

    # 主キーは「1行が何を表すか（粒度）」の手がかりなので、複合キーは構成順で明示する
    pk_cols, pk_src = effective_pk(profile, meta, tname)
    note = {"override": "（人が指定）", "declared": "", "none": ""}[pk_src]
    if len(pk_cols) > 1:
        lines.append(f"主キー{note}: ({', '.join(pk_cols)}) の複合キー → この組み合わせで1行が一意。"
                     f"結合するときは{len(pk_cols)}列すべてを条件にする。")
    elif len(pk_cols) == 1:
        lines.append(f"主キー{note}: {pk_cols[0]}")
    else:
        lines.append("主キー: なし（宣言が無く、指定もされていない）。"
                     "重複行があり得るので COUNT(DISTINCT ...) の要否に注意する。")

    mcols = tmeta.get("columns") or {}
    lines.append("列:")
    for c in t["columns"]:
        cm = (mcols.get(c["name"])) or {}
        parts = [f"- {c['name']} {c['type']}".rstrip()]
        if c["pk"]:
            parts.append("PK")
        if cm.get("description"):
            parts.append(f": {cm['description']}")
        stat = t.get("col_stats", {}).get(c["name"]) or {}
        if "values" in stat:
            parts.append(f"/ 値: {_fmt_value_list(stat['values'], cm.get('values'))}")
        elif cm.get("values"):
            vv = ", ".join(f"{k}={v}" for k, v in cm["values"].items())
            parts.append(f"/ コード値: {vv}")
        elif "min" in stat:
            parts.append(f"/ 範囲: {stat['min']} 〜 {stat['max']}")
        lines.append(" ".join(parts))
    if t.get("sample_rows"):
        lines.append(f"サンプル行 {t['sample_columns']}:")
        for r in t["sample_rows"][:3]:
            lines.append(f"  {r}")

    tgl = table_glossary(meta, tname)
    if tgl:
        lines.append(f"{tname} の業務用語（質問にこの言葉が出たら必ずこの定義に従う）:")
        lines.extend(glossary_lines(tgl))
    return "\n".join(lines)


def _sibling_groups(by_group: dict) -> list:
    """同じ名前の表（接頭辞を除いた部分）を持つまとまり同士を束ねて返す。

    生産実績__daily と 生産実績_関西工場__daily のような対を見つける。
    名前の一致だけで判定し、意味までは断定しない（文面も事実だけ言う）。
    """
    suffix_owner: dict = {}
    for g, ts in by_group.items():
        for t in ts:
            suffix_owner.setdefault(t.split("__", 1)[1], set()).add(g)
    parent = {g: g for g in by_group}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for gs in suffix_owner.values():
        gs = sorted(gs)
        for other in gs[1:]:
            parent[find(other)] = find(gs[0])
    fams: dict = {}
    for g in by_group:
        fams.setdefault(find(g), []).append(g)
    return sorted(sorted(v) for v in fams.values() if len(v) > 1)


def db_text(alias: str, db_path, tables: list[str] | None, full: bool) -> str:
    """1DB分の説明テキスト（プロファイル＋メタの合成）。"""
    profile = profile_db(db_path)
    meta = load_meta(db_path)
    names = tables or list(profile["tables"].keys())

    shown = set(names)
    limited = tables is not None and len(shown) < len(profile["tables"])

    lines = []
    lines.append("## 使えるデータ")
    if limited:
        # 絞っていることを明示しないと、AIは知識として知っている他データの話を
        # 始め、最後に「使えません」と言う（利用者からは「できないのに答える」に見える）
        lines.append(
            "※ 利用者がいま対象にしているのは、下に挙げる表だけです。"
            "ここに無いデータは存在しないものとして答えてください。"
            "他の表があるかのような案内・前置き・質問返しはしないこと。"
            "対象外の話を求められたら、サイドバーの SQLite3 でその表に"
            "チェックを入れるよう一言で伝えてください。")

    # 表名の接頭辞（まとまり）ごとに、表示中の表を束ねる
    by_group: dict = {}
    for t in names:
        if "__" in t:
            by_group.setdefault(t.split("__", 1)[0], []).append(t)
    gmeta = db_groups(meta)

    # 同じ名前の表を持つまとまり同士は「同じ領域の拠点・区分違い」。
    # スキーマから機械的に分かることは人に書かせない（書くと表の入れ替えで
    # 腐る）。表示中の表だけから導くので、選択外のまとまりの名前は漏れない。
    for fam in _sibling_groups(by_group):
        lines.append(
            "※ " + "・".join(fam)
            + " は同じ構成の表を持つまとまりです（拠点・区分などの分かれ）。"
              "全体・合計を求められたら、該当する表を UNION ALL で合算すること。"
              "どれか1つのまとまりを黙って代表にしない。")

    # まとまりごとのメモ（複数の表にまたがる前提）。表示中のぶんだけ渡す
    for g in sorted(by_group):
        memo = (gmeta.get(g) or {}).get("description")
        if memo:
            lines.append(f"【{g}】" + chr(10) + memo)
    lines.append("")
    if full:
        for tname in names:
            lines.append(table_text(alias, tname, profile, meta, full=True))
            lines.append("")
    else:
        lines.append("テーブル一覧:")
        for tname in names:
            lines.append(table_text(alias, tname, profile, meta, full=False))
        lines.append("")

    # 表を絞っているときは、関連・用語・例文もその表のものだけにする。
    # ここを素通しにすると、載せていない表の名前がSQL例文などから漏れ、
    # AIが「あるはず」と判断してその表を読みに行ってしまう。
    def _mentions_only_shown(text: str) -> bool:
        """その文が触れている表が、すべて表示中の表かどうか。"""
        hit = [t for t in profile["tables"] if re.search(
            r"(?<![\w.])" + re.escape(t) + r"(?![\w])", str(text or ""))]
        return bool(hit) and all(t in shown for t in hit)

    rels = [r for r in (meta.get("relationships") or [])]
    if limited:
        rels = [r for r in rels
                if _mentions_only_shown(f"{r.get('from')} {r.get('to')}")]
    fk_lines = []
    for tname in names:
        for fk in profile["tables"].get(tname, {}).get("fks", []):
            fk_lines.append(f"- {tname}.{fk['from']} = {fk['table']}.{fk['to']} (FK宣言)")
    if rels or fk_lines:
        lines.append("結合キー（JOINにはこれを使う）:")
        if rels:
            # 多重度の読み方は1回だけ書き、既定（多対1）の関連には記号だけ添える。
            # 全件に日本語を添えると、関連の多いDBでプロンプトが倍以上に伸びる
            lines.append(f"  ※ 多重度は「子側:親側」。{CARD_DEFAULT}＝多対1（子は必ず親を1つ持つ。親には子が無いこともある）。"
                         "0.. は「相手の無い行がある」の意味で、その行を落としたくない集計ではその表を LEFT JOIN で残す")
        lines.extend(fk_lines)
        for r in rels:
            pr = rel_pairs(r, "")
            card = ""
            if r.get("cardinality"):
                cn = card_norm(r.get("cardinality")) or CARD_DEFAULT
                # 既定以外の関連にだけ、両端の意味を日本語で添える（記号だけでは AI が読み違える）
                card = (f" ({cn}: {card_text(cn, pr[0][1], pr[1][1])})" if pr and cn != CARD_DEFAULT
                        else f" ({cn})")
            if pr and len(pr[2]) > 1:
                (fa, ftb), (ta, ttb), pairs = pr
                fh = ftb if not fa else f"{fa}.{ftb}"
                th = ttb if not ta else f"{ta}.{ttb}"
                conds = " AND ".join(f"{fh}.{fc} = {th}.{tc}" for fc, tc in pairs)
                lines.append(f"- {conds}{card}"
                             f" ※複合キー: {len(pairs)}列すべてを同時に結合条件へ。"
                             "片方の列だけで結ばない")
            else:
                lines.append(f"- {r.get('from')} = {r.get('to')}{card}")
        lines.append("")

    def _no_hidden_tables(text: str) -> bool:
        """文中に出てくる表が、すべて表示中か（表名が出てこなければ True）。"""
        hit = [t for t in profile["tables"] if re.search(
            r"(?<![\w.])" + re.escape(t) + r"(?![\w])", str(text or ""))]
        return all(t in shown for t in hit)

    gl = db_glossary(meta)
    if limited and gl:
        # SQL式は表示表しか引かないもの、説明文も表示外の表に触れないものだけ。
        # 説明文を素通しにすると、選択外の表の名前と役割がここから漏れる
        gl = {k: v for k, v in gl.items()
              if (not (v or {}).get("sql") or _mentions_only_shown((v or {}).get("sql")))
              and _no_hidden_tables((v or {}).get("description"))}
    if gl:
        lines.append("テーブルをまたぐ業務用語（質問にこの言葉が出たら必ずこの定義に従う）:")
        lines.extend(glossary_lines(gl))
        lines.append("")

    exs = meta.get("examples") or []
    if limited:
        exs = [e for e in exs if _mentions_only_shown(e.get("sql"))]
    if exs:
        lines.append("正しいと確認済みの質問とSQLの例:")
        for ex in exs:
            lines.append(f"Q: {ex.get('q')}")
            # 説明は「この例をどう読むか」の注意書き。人が書いたときだけ載せる
            if ex.get("description"):
                lines.append(f"補足: {ex['description']}")
            lines.append(f"SQL: {ex.get('sql')}")
        lines.append("")
    return "\n".join(lines)


#: 組み立て済みのカタログ本文。DBが多いと1回あたり数十msかかり、
#: 質問のたび・対象を選び直すたびに作り直すのは無駄なので覚えておく。
_TEXT_CACHE: dict = {}


def _text_key(alias: str, path, tables, full: bool):
    """中身が変わったら別物になるキー。DB・メタ・プロファイルの更新時刻を見る。"""
    p = Path(path)

    def stamp(f: Path) -> int:
        try:
            return f.stat().st_mtime_ns
        except OSError:
            return 0

    return (alias, str(p), tuple(tables or ()), full,
            stamp(p), stamp(meta_path(p)), stamp(_cache_path(p)))


def forget(db_path) -> None:
    """そのDBについて覚えているものを捨てる。DBを消したときに呼ぶ。

    本文のキャッシュは更新時刻で自動的に切り替わるが、プロファイルの
    キャッシュはファイルとして残る。DBが無くなったあとも残っていると、
    同じ名前で作り直したときに古い中身が出てくる。
    """
    p = Path(db_path)
    try:
        _cache_path(p).unlink(missing_ok=True)
        # 控えが無くなれば次は全部数え直すので、「数え直し待ち」の印も要らない
        _recount_path(p).unlink(missing_ok=True)
    except OSError as e:
        print(f"[catalog] キャッシュを消せませんでした: {e}")
    for key in [k for k in _TEXT_CACHE if k[1] == str(p)]:
        _TEXT_CACHE.pop(key, None)


def db_text_cached(alias: str, path, tables=None, full: bool = True) -> str:
    """db_text の結果を使い回す版。カタログを直せば自動で作り直される。"""
    try:
        key = _text_key(alias, path, tables, full)
    except Exception:
        return db_text(alias, path, tables, full=full)
    hit = _TEXT_CACHE.get(key)
    if hit is None:
        hit = db_text(alias, path, tables, full=full)
        if len(_TEXT_CACHE) > 64:            # 古い世代が溜まりすぎないように
            _TEXT_CACHE.clear()
        _TEXT_CACHE[key] = hit
    return hit


def inline_length(scope: list[dict]) -> int:
    """詳細版カタログの文字数（列名までAIに渡せるかの判断に使う）。"""
    return sum(len(db_text_cached(s["alias"], s["path"], s.get("tables"), full=True))
               for s in (scope or []))


def inline_limit() -> int:
    """カタログを全文のまま入れる上限の天井（モデルを知らない呼び出し向け）。

    実効値は選択中モデルの文脈量から自動で決まる（models.inline_limit_for）ので、
    通常は prompt_for_scope に limit を渡す。ここはモデルが分からない場面の
    フォールバック（天井値）。読めなければ env の初期値に落とす。
    """
    try:
        import models
        return models.prompt_inline_limit()
    except Exception:
        return config.PROMPT_INLINE_LIMIT_CHARS


def prompt_for_scope(scope: list[dict], limit: int | None = None,
                     admin: bool = True) -> str:
    """選択スコープ全体のカタログテキスト。

    全文が上限（limit。省略時は管理者設定/env）以下なら詳細をインライン、
    超えるなら要約のみ（詳細は describe_table ツールで取得させる）。
    limit は「選択中のモデルが一度に読める量」から呼び出し側が渡せる
    （models.inline_limit_for 参照。固定値だと小さいモデルで溢れるため）。
    """
    if not scope:
        # 一般利用者に「取り込み画面で作って」と言わせない。
        # その画面は管理者専用で、メニューにも出ていない
        return ("（対象にできるテーブルがありません。"
                + ("「データ取り込み」でデータを入れるよう案内してください。"
                   if admin else
                   "サイドバーの一覧でチェックを入れるか、"
                   "データが入っていないことを管理者に伝えるよう案内してください。"
                   "取り込み画面は管理者専用なので、利用者には案内しないこと。")
                + "）")
    full = "\n".join(db_text_cached(s["alias"], s["path"], s.get("tables"), full=True)
                     for s in scope)
    if len(full) <= (limit if limit is not None else inline_limit()):
        return full
    compact = "\n".join(db_text_cached(s["alias"], s["path"], s.get("tables"), full=False)
                        for s in scope)
    # ここに載っているのはテーブル単位の説明までで、列名は入っていない。
    # それを言わずに渡すと「その列は無い」と早合点して、できることまで断ってしまう。
    return (compact + "\n"
            "【重要】対象のDBが多いため、上には各テーブルの説明までしか載せていません。"
            "**列名は1つも載っていません。**\n"
            "そのため、上に見当たらないという理由で「その列は無い」「そのテーブルは無い」と"
            "判断してはいけません。必要な列があるかどうかは、必ず describe_table を呼んで"
            "確かめること。名前から中身が推測できるテーブル（商品なら products、"
            "社員なら employees など）は、まず describe_table で列を見てから答えること。\n"
            "ユーザーに「その情報は無い」と答えてよいのは、関係しそうなテーブルを"
            "describe_table で実際に確認した後だけです。")


def describe_table_text(scope: list[dict], db_alias: str, tname: str) -> str:
    """describe_table ツールの実体。alias と テーブル名から詳細テキストを返す。"""
    # "alias.table" 形式で渡された場合に対応。
    # AIは db を指定したうえで table にも "alias.table" を入れてくることがある
    # （カタログには常にその形で載っているため）。db の有無に関係なく、
    # 先頭がいずれかのDBエイリアスに一致するときだけ剥がす。テーブル名そのものに
    # "." が入っている可能性を潰さないよう、一致しないときは触らない。
    if "." in tname:
        head, rest = tname.split(".", 1)
        known = {s["alias"].lower() for s in scope}
        if head.lower() in known and rest:
            if not db_alias or str(db_alias).lower() == head.lower():
                db_alias, tname = head, rest
    if not db_alias and scope:
        entry = scope[0]              # DBは常に1つ。呼ぶ側が名前を知る必要はない
    else:
        entry = next((s for s in scope if s["alias"].lower() == str(db_alias).lower()), None)
    if entry is None:
        aliases = ", ".join(s["alias"] for s in scope)
        return f"エラー: DBエイリアス '{db_alias}' は選択されていません。選択中: {aliases}"
    profile = profile_db(entry["path"])
    meta = load_meta(entry["path"])
    # 「そもそも無い」を先に見る。順番が逆だと、存在しない表に対して
    # 「対象に入っていません。チェックを入れてください」と案内してしまい、
    # 入れようにも一覧に出てこないので堂々巡りになる
    if tname not in profile["tables"]:
        cand = ", ".join(profile["tables"].keys())
        return f"エラー: テーブル '{tname}' は {db_alias} にありません。存在するテーブル: {cand}"
    if entry.get("tables") and tname not in entry["tables"]:
        # 利用者が対象から外した表。説明も見せない（中身と扱いを揃える）
        return (f"エラー: テーブル '{tname}' は実在しますが、いまの対象に入っていません。"
                "サイドバーの一覧でチェックを入れると使えます。")
    return table_text(entry["alias"], tname, profile, meta, full=True)


# ==========================================================================
# ===== 元 verify.py
# 相互検証（検算）。同じ数字を独立した2つの経路で計算して突き合わせる。
#
# text-to-SQL の最大のリスクは「もっともらしいが間違っているSQL」ではなく、
# 「正しいSQLなのに、業務的には別の数字を指している」ことにある。
# 実際、demo_sales の「売上」は明細から数えると1.23億、請求から数えると0.85億で、
# どちらのSQLも正しい。差の3,866万円は未請求の受注339件だった。
# どのSQLを書くかで答えが1.5倍変わるのに、聞いた人にはそれが見えない。
#
# そこで、カタログに「一致するはずの2つの式」を検算ルールとして登録しておき、
# AIがそのテーブルに触れるSQLを実行するたびに突き合わせる。
#
#   data/<DB>.db.meta.yaml:
#     checks:
#       - name: 入金と請求（入金済）の一致
#         left:  {label: 入金の合計,          sql: SELECT SUM(amount) FROM demo_sales.payments}
#         right: {label: 請求のうち入金済み,   sql: SELECT SUM(amount) FROM demo_sales.invoices WHERE paid_flag = 1}
#         tolerance_pct: 0.1        # 許容差（%）。これ以内なら一致とみなす
#         drilldown: SELECT ...     # 不一致のとき、差の実体を見せるSQL（任意）
#         enabled: true
#
# 設計上の約束:
#   * 左右のSQLは「1行1列のスカラ」を返すこと（SUM や COUNT）。
#   * 検算は質問のたびに走るが、結果はデータの版（DBファイルのmtime）で
#     キャッシュするので、実際に実行されるのはデータが変わった後の最初の1回だけ。
#   * 壊れた検算ルール（SQLエラー）は黙って飛ばす。質問への回答を止めないため。
#     ルール自体の点検は、カタログ画面の「検算」から人が行う。
# ==========================================================================
import re
from pathlib import Path

import db

#: 許容差の既定（%）。丸め誤差を拾わない程度に小さく。
DEFAULT_TOLERANCE_PCT = 0.5
#: 不一致時に内訳SQLで見せる行数。
DRILL_ROWS = 8
#: 検算結果のキャッシュ。キーは（ルールの中身, データの版）。
_verify_cache: dict = {}
_CACHE_MAX = 300


# =============================================================================
# ルールの読み出し
# =============================================================================

def normalize(raw) -> list[dict]:
    """meta の checks をあるべき形に揃える。壊れた項目は落とす。"""
    out = []
    for c in (raw or []):
        if not isinstance(c, dict):
            continue
        left, right = c.get("left") or {}, c.get("right") or {}
        lsql = str(left.get("sql") or "").strip()
        rsql = str(right.get("sql") or "").strip()
        if not lsql or not rsql:
            continue
        try:
            tol = float(c.get("tolerance_pct", DEFAULT_TOLERANCE_PCT))
        except (TypeError, ValueError):
            tol = DEFAULT_TOLERANCE_PCT
        out.append({
            "name": str(c.get("name") or "検算").strip(),
            "left": {"label": str(left.get("label") or "左"), "sql": lsql},
            "right": {"label": str(right.get("label") or "右"), "sql": rsql},
            "tolerance_pct": max(0.0, tol),
            "drilldown": str(c.get("drilldown") or "").strip(),
            "enabled": c.get("enabled", True) is not False,
        })
    return out


def checks_for(scope: list[dict]) -> list[dict]:
    """選択中のDB群に登録されている検算ルール（有効なものだけ）。"""
    import catalog

    out = []
    for s in scope or []:
        meta = s.get("meta") or catalog.load_meta(s["path"])
        for c in normalize(meta.get("checks")):
            if c["enabled"]:
                out.append({**c, "owner": s.get("alias") or ""})
    return out


# =============================================================================
# 「このSQLはどのテーブルに触れているか」
# =============================================================================

def tables_in(sql: str, scope: list[dict]) -> set:
    """SQLが触れている (alias, table) の集合。名前の照合だけで判定する。"""
    found = set()
    for s in scope or []:
        alias = str(s.get("alias") or "")
        for t in (s.get("tables") or []):
            name = str(t)
            qualified = alias and re.search(
                r'(?<![\w."])' + re.escape(alias) + r'\s*\.\s*"?' + re.escape(name) + r'"?(?![\w])',
                sql, re.IGNORECASE)
            bare = re.search(r'(?<![\w."])"?' + re.escape(name) + r'"?(?![\w])',
                             sql, re.IGNORECASE)
            if qualified or bare:
                found.add((alias, name))
    return found


# =============================================================================
# 実行
# =============================================================================

def _scalar(sql: str, scope: list[dict]):
    """1行1列のSELECTを実行して数値を返す。数値でなければ ValueError。"""
    columns, rows, _ = db.run_select(sql, scope, max_rows=1)
    v = rows[0][0] if rows else None
    if v is None:
        return 0.0                      # SUMが空のときのNULLは0として扱う
    return float(v)


def _fingerprint(check: dict) -> tuple:
    return (check["name"], check["left"]["sql"], check["right"]["sql"],
            check["tolerance_pct"], check["drilldown"])


def _check_key(check: dict) -> str:
    """同じ名前の検算を見分ける短い識別子（起動しても変わらない）。"""
    return hashlib.md5("||".join(str(x) for x in _fingerprint(check))
                       .encode("utf-8")).hexdigest()[:8]


def _version_key(version: tuple) -> str:
    """データの版を、起動しても変わらない短い文字列にする。

    hash() は文字列に対して起動ごとに違う値を返すので、これを既読の鍵に
    使うと、再起動しただけで同じ警告がまた出る（_check_key と同じ理由で md5）。
    """
    return hashlib.md5("||".join(f"{p}:{m}" for p, m in version)
                       .encode("utf-8")).hexdigest()[:8]


def _data_version(check: dict, scope: list[dict]) -> tuple:
    """検算が読むDBファイルの版。これが変わったら計算し直す。"""
    text = " ".join([check["left"]["sql"], check["right"]["sql"], check["drilldown"]])
    stamps = []
    for s in db.narrow_scope(text, scope):
        try:
            stamps.append((str(s["path"]), Path(s["path"]).stat().st_mtime_ns))
        except OSError:
            stamps.append((str(s["path"]), 0))
    return tuple(sorted(stamps))


def run_check(check: dict, scope: list[dict], use_cache: bool = True) -> dict:
    """検算を1本実行する。

    戻り値:
      {"ok_run": bool, "match": bool, "left": float, "right": float,
       "diff": float, "pct": float|None, "version": str,
       "drill": {"columns", "rows", "truncated"} | None, "error": str|None}
    """
    version = _data_version(check, scope)
    key = (_fingerprint(check), version)
    if use_cache and key in _verify_cache:
        return _verify_cache[key]

    res: dict = {"ok_run": False, "match": True, "left": None, "right": None,
                 "diff": None, "pct": None, "drill": None, "error": None,
                 "version": _version_key(version)}
    try:
        lv = _scalar(check["left"]["sql"], scope)
        rv = _scalar(check["right"]["sql"], scope)
    except Exception as e:
        res["error"] = str(e).splitlines()[0][:200]
        _remember(key, res)
        return res

    diff = lv - rv
    base = max(abs(lv), abs(rv))
    pct = (abs(diff) / base * 100) if base else 0.0
    match = pct <= check["tolerance_pct"]
    res.update({"ok_run": True, "match": match, "left": lv, "right": rv,
                "diff": diff, "pct": round(pct, 2)})

    if not match and check["drilldown"]:
        try:
            columns, rows, truncated = db.run_select(
                check["drilldown"], scope, max_rows=DRILL_ROWS)
            res["drill"] = {"columns": columns,
                            "rows": [list(r) for r in rows],
                            "truncated": truncated}
        except Exception as e:
            res["drill"] = {"error": str(e).splitlines()[0][:160]}

    _remember(key, res)
    return res


def _remember(key, res) -> None:
    if len(_verify_cache) > _CACHE_MAX:
        _verify_cache.clear()
    _verify_cache[key] = res


def clear_cache() -> None:
    """テスト用。"""
    _verify_cache.clear()


# =============================================================================
# 質問への割り込み（ツール実行後に呼ばれる）
# =============================================================================

def alerts_for(sql_texts: list[str], scope: list[dict]) -> list[dict]:
    """実行されたSQL群に関係する検算を走らせ、不一致だけを返す。

    一致した検算・実行できなかった検算は何も言わない
    （毎回「問題ありません」と言われても読まれなくなるだけ）。
    """
    texts = [t for t in (sql_texts or []) if t and t.strip()]
    if not texts or not scope:
        return []
    try:
        checks = checks_for(scope)
    except Exception:
        return []
    if not checks:
        return []

    touched = set()
    for t in texts:
        touched |= tables_in(t, scope)
    if not touched:
        return []

    alerts = []
    for check in checks:
        involved = tables_in(check["left"]["sql"] + " " + check["right"]["sql"], scope)
        if not (involved & touched):
            continue
        res = run_check(check, scope)
        if not res["ok_run"] or res["match"]:
            continue
        alerts.append({
            # 同じ名前の検算が拠点ごとにあるので、SQLまで含めた指紋で区別する。
            # hash() はプロセスごとに変わる（再起動で同じ警告が出直す）ので使わない
            "key": f"verify||{check['owner']}||{check['name']}"
                   f"||{_check_key(check)}||{res['version']}",
            "name": check["name"],
            "left_label": check["left"]["label"], "left": res["left"],
            "right_label": check["right"]["label"], "right": res["right"],
            "diff": res["diff"], "pct": res["pct"],
            "tolerance_pct": check["tolerance_pct"],
            "drill": res["drill"],
        })
    return alerts


def _fmt(v) -> str:
    if v is None:
        return "—"
    return f"{v:,.4f}".rstrip("0").rstrip(".") if v % 1 else f"{int(v):,}"


def llm_note(alert: dict) -> dict:
    """LLMのツール結果に混ぜる、検算の注意書き。"""
    note = {
        "check": alert["name"],
        alert["left_label"]: alert["left"],
        alert["right_label"]: alert["right"],
        "difference": alert["diff"],
        "difference_pct": alert["pct"],
        "instruction": ("この2つの数字は一致するはずですが食い違っています。"
                        "回答では、どちらの数字を使ったのかと、この差異があることを"
                        "必ず注記してください。差異の理由を推測で断定しないこと。"),
    }
    drill = alert.get("drill") or {}
    if drill.get("rows"):
        note["difference_detail_sample"] = {
            "columns": drill["columns"], "rows": drill["rows"][:3]}
    return note


def render_item(alert: dict) -> dict:
    """画面に出す検算カード。分析結果と同じ report の形で描ける。"""
    tables = [{
        "name": "2つの経路の比較",
        "columns": ["経路", "値"],
        "rows": [(alert["left_label"], alert["left"]),
                 (alert["right_label"], alert["right"]),
                 ("差", alert["diff"]),
                 ("差の割合", f"{alert['pct']}%（許容 {alert['tolerance_pct']}%）")],
    }]
    notes = [f"「{alert['left_label']}」と「{alert['right_label']}」は一致するはず"
             f"ですが、{_fmt(abs(alert['diff']))}（{alert['pct']}%）食い違っています。"]
    drill = alert.get("drill") or {}
    if drill.get("rows"):
        tables.append({"name": "差の内訳（先頭のみ）",
                       "columns": drill["columns"], "rows": drill["rows"]})
        notes.append("内訳の表は差の実体の一部です。全体はデータカタログの"
                     "「検算」で確認できます。")
    elif drill.get("error"):
        notes.append(f"内訳SQLは実行できませんでした: {drill['error']}")
    notes.append("この検算ルールはデータカタログの「用語集・例文 → 検算」で"
                 "管理されています。差が正しい業務状態なら、許容差を広げるか"
                 "ルールを無効にしてください。")
    return {"role": "assistant", "kind": "report",
            "title": f"⚠ 検算: {alert['name']}",
            "tables": tables, "notes": notes,
            "verify_key": alert["key"]}


# ==========================================================================
# ===== 元 sqlusage.py
# 過去の分析で「実際に使われた」結合を数える。
#
# ER図が描いているのは宣言された関連で、実際に通った道ではない。
# チャット履歴には実行されたSQLが全部残っているので、そこからJOINを取り出して
# 数えると、次の3つが見えるようになる。
#
#   よく通る道       … 太く描く。分析の主要動線
#   誰も通らない道   … 灰色にする。検算されていない経路でもある
#                      （実際、demo_sales で3,866万円の未請求が見つかったのは
#                        一度も使われていなかった invoices への経路の上だった）
#   登録の無い道     … AIが実際に結合しているのにカタログに無い。
#                      「関連の候補」に実績つきで出す。登録すべきか、
#                      AIが誤った結合をしているかのどちらかで、どちらでも知る価値がある
#
# 解析は正規表現＋カタログのプロファイル（テーブル・列の一覧）で行う。
# SQLパーサは入れない。ここでの用途は「多い・少ない・ゼロ」が分かればよく、
# 多少の取りこぼしで結論が変わらないため。
# ==========================================================================
import json
import re
from pathlib import Path

import catalog
import config
import db

#: エイリアスとして解釈してはいけない語。
_sqlusage_RESERVED = {"on", "using", "where", "group", "order", "left", "right", "inner",
             "outer", "cross", "natural", "join", "as", "select", "from", "limit",
             "having", "union", "all", "and", "or", "not", "set", "by"}

_FROM_RE = re.compile(
    r'\b(?:from|join)\s+("?[\w一-龠ぁ-んァ-ヶ．.]+"?)(?:\s+(?:as\s+)?([A-Za-z_]\w*))?',
    re.IGNORECASE)
_USING_RE = re.compile(
    r'\bjoin\s+("?[\w一-龠ぁ-んァ-ヶ．.]+"?)(?:\s+(?:as\s+)?([A-Za-z_]\w*))?'
    r'\s+using\s*\(\s*"?(\w+)"?\s*\)', re.IGNORECASE)
_ON_RE = re.compile(
    r'\bon\s+("?[\w一-龠ぁ-んァ-ヶ．.]+"?)\s*=\s*("?[\w一-龠ぁ-んァ-ヶ．.]+"?)',
    re.IGNORECASE)


# =============================================================================
# 履歴からSQLを集める
# =============================================================================

def _walk_sql(node, acc: list) -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "sql" and isinstance(v, str) and v.strip():
                acc.append(v)
            else:
                _walk_sql(v, acc)
    elif isinstance(node, list):
        for v in node:
            _walk_sql(v, acc)


#: 会話ファイル1つぶんの読み取り結果の控え。
#: キー=パス、値=(更新時刻, 大きさ, 作成日時, SQLの集合)。
#: 会話は増えるだけで、済んだ会話の中身は変わらない。にもかかわらず、カタログを
#: 開くたびに全員ぶんの会話ファイルを読み直していた（50人×数百件で毎回数秒）。
#: 変わっていないファイルは読み直さない（カタログの _read_yaml と同じ手口）。
_sqls_cache: dict = {}
_SQLS_CACHE_MAX = 4000


def _sqls_of_chat(f: Path) -> tuple:
    """1つの会話ファイルから (作成日時, SQLの集合) を取り出す。控えつき。"""
    st = f.stat()
    hit = _sqls_cache.get(str(f))
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2], hit[3]
    data = json.loads(f.read_text(encoding="utf-8"))
    seen: set = set()
    for item in data.get("render_log") or []:
        if item.get("kind") == "sql" and item.get("sql"):
            seen.add(str(item["sql"]).strip())
    buf: list = []
    for m in data.get("messages") or []:
        for tc in (m.get("tool_calls") or []):
            try:
                args = json.loads((tc.get("function") or {}).get("arguments") or "{}")
            except Exception:
                continue
            _walk_sql(args, buf)
    seen |= {s.strip() for s in buf}
    created = str(data.get("created_at") or "")
    if len(_sqls_cache) > _SQLS_CACHE_MAX:
        _sqls_cache.clear()                # 増えすぎたら丸ごと捨てる（作り直せる）
    _sqls_cache[str(f)] = (st.st_mtime_ns, st.st_size, created, seen)
    return created, seen


def collect_sqls(days: int | None = None, user: str | None = None) -> tuple:
    """全ユーザーのチャット履歴から実行SQLを集める。

    同じSQLが画面用の写しとツール呼び出しの両方に残っているので、
    会話単位で重複を除く。戻り値: (SQLのリスト, 会話数)

    days / user を指定すると、その範囲の会話だけを見る。利用状況の
    「使われたデータ」はこれで絞る（絞らないと、画面の期間を変えても
    数字が動かず、同じ画面に別の母数が同居することになる）。
    ER図に重ねる分は全期間で見たいので、既定は絞らない。
    """
    from datetime import datetime as _dtm, timedelta as _tdl
    limit = _dtm.now() - _tdl(days=days) if days else None
    sqls: list[str] = []
    users = Path(config.USER_META_DIR)
    chats = 0
    if not users.exists():
        return sqls, 0
    for f in users.glob("*/chats/*.json"):
        if f.name == "index.json":
            continue
        if user and f.parent.parent.name.lower() != str(user).lower():
            continue
        try:
            created, seen = _sqls_of_chat(f)
        except Exception:
            continue
        if limit and created and created[:19] < limit.strftime("%Y-%m-%dT%H:%M:%S"):
            continue
        chats += 1
        sqls.extend(seen)
    return sqls, chats


# =============================================================================
# JOIN の解決
# =============================================================================

def _entries() -> list[dict]:
    """全DBのプロファイル（テーブル・列）。名前解決の台帳になる。"""
    out = []
    for p in db.list_db_files():
        try:
            out.append({"alias": db.alias_for(p), "path": p,
                        "profile": catalog.profile_db(p)})
        except Exception:
            continue
    return out


def _resolve_table(raw: str, entries: list[dict], hint_aliases: set):
    """'demo_sales.orders' や 'orders' を (DBエイリアス, テーブル) にする。"""
    name = raw.strip().strip('"')
    if "." in name:
        prefix, _, rest = name.partition(".")
        rest = rest.strip('"')
        for e in entries:
            if e["alias"].lower() == prefix.lower() and rest in e["profile"]["tables"]:
                return (e["alias"], rest)
        return None
    hits = [e["alias"] for e in entries if name in e["profile"]["tables"]]
    if len(hits) == 1:
        return (hits[0], name)
    if hits:
        # 同名テーブルが複数DBにある。同じSQLに出てきたDBを優先する
        for a in hits:
            if a in hint_aliases:
                return (a, name)
    return None


def _columns_of(entries: list[dict], alias: str, table: str) -> set:
    for e in entries:
        if e["alias"] == alias:
            t = e["profile"]["tables"].get(table) or {}
            return {c["name"] for c in t.get("columns", [])}
    return set()


def _edge_key(a: tuple, b: tuple) -> str:
    x, y = ".".join(a), ".".join(b)
    return f"{x}||{y}" if x <= y else f"{y}||{x}"


def joins_in(sql: str, entries: list[dict]) -> list[tuple]:
    """1本のSQLから、(端点, 端点) のリストを取り出す。端点 = (alias, table, column)。"""
    flat = " ".join(sql.split())

    # 出現順のテーブルと、エイリアス→テーブルの対応
    order: list[tuple] = []
    alias_map: dict = {}
    hint = {e["alias"] for e in entries
            if re.search(r'(?<![\w."])' + re.escape(e["alias"]) + r'\s*\.',
                         flat, re.IGNORECASE)}
    for m in _FROM_RE.finditer(flat):
        raw, al = m.group(1), (m.group(2) or "")
        resolved = _resolve_table(raw, entries, hint)
        if resolved is None:
            continue
        order.append(resolved)
        alias_map[resolved[1].lower()] = resolved          # テーブル名でも引ける
        if al and al.lower() not in _sqlusage_RESERVED:
            alias_map[al.lower()] = resolved

    out: list[tuple] = []

    # JOIN ... USING(col): 相手は「それより前に出た、同じ列を持つテーブル」
    for m in _USING_RE.finditer(flat):
        raw, col = m.group(1), m.group(3)
        right = _resolve_table(raw, entries, hint)
        if right is None:
            continue
        try:
            pos = order.index(right)
        except ValueError:
            continue
        left = next((t for t in reversed(order[:pos])
                     if col in _columns_of(entries, *t)), None)
        if left and col in _columns_of(entries, *right):
            out.append(((*left, col), (*right, col)))

    # JOIN ... ON a.x = b.y
    for m in _ON_RE.finditer(flat):
        ends = []
        for side in (m.group(1), m.group(2)):
            side = side.strip().strip('"')
            if "." not in side:
                break
            qual, _, col = side.rpartition(".")
            qual = qual.strip('"')
            t = None
            if "." in qual:                       # demo_sales.orders.customer_id
                t = _resolve_table(qual, entries, hint)
            else:                                 # o.customer_id / orders.customer_id
                t = alias_map.get(qual.lower())
            if t is None or col not in _columns_of(entries, *t):
                break
            ends.append((*t, col))
        if len(ends) == 2 and ends[0][:2] != ends[1][:2]:
            out.append((ends[0], ends[1]))
    return out


# =============================================================================
# 集計とAPI
# =============================================================================

def usage_counts() -> dict:
    """全履歴のJOINを数える。{edge_key: {"from","to","count"}}"""
    entries = _entries()
    sqls, chats = collect_sqls()
    edges: dict = {}
    tables: dict = {}
    for sql in sqls:
        for a, b in joins_in(sql, entries):
            key = _edge_key(a, b)
            hit = edges.setdefault(key, {"from": list(a), "to": list(b), "count": 0})
            hit["count"] += 1
        low = sql.lower()
        for e in entries:
            for t in e["profile"]["tables"]:
                if re.search(r'(?<![\w."])' + re.escape(t.lower()) + r'(?![\w])', low):
                    tables[f"{e['alias']}.{t}"] = tables.get(f"{e['alias']}.{t}", 0) + 1
    return {"edges": edges, "tables": tables,
            "scanned": {"chats": chats, "sqls": len(sqls)}}


def _declared_pairs(entries: list[dict]) -> set:
    """カタログ/FKに登録済みの結合（端点の組）。"""
    cat_entries = [{"alias": e["alias"], "profile": e["profile"],
                    "meta": catalog.load_meta(e["path"])} for e in entries]
    out = set()
    for edge in catalog.collect_edges(cat_entries):
        fa, ftb, _ = edge["from"]
        ta, ttb, _ = edge["to"]
        for fc, tc in (edge.get("pairs") or [[edge["from"][2], edge["to"][2]]]):
            out.add(_edge_key((fa, ftb, fc), (ta, ttb, tc)))
    return out


def usage_for(alias: str) -> dict:
    """ER図に重ねるためのデータ（このDBのキャンバス向け）。"""
    data = usage_counts()
    return {
        "edges": {k: v["count"] for k, v in data["edges"].items()},
        "tables": {k: n for k, n in data["tables"].items()
                   if k.startswith(alias + ".")},
        "scanned": data["scanned"],
    }


def suggestions_for(alias: str, profile: dict, meta: dict) -> list[dict]:
    """実際に使われているのにカタログに無い結合を「関連の候補」に出す。

    形は catalog.join_suggestions と同じ。from 側は必ずこのDBのテーブルにする
    （関連はそのDBの .meta.yaml に書かれるため）。
    """
    entries = _entries()
    if not entries:
        return []
    declared = _declared_pairs(entries)
    data = usage_counts()

    out = []
    for key, e in sorted(data["edges"].items(), key=lambda kv: -kv[1]["count"]):
        if key in declared:
            continue
        a, b = tuple(e["from"]), tuple(e["to"])
        # from 側をこのDBに揃える。どちらもこのDBでなければ、この画面では出さない
        if a[0] != alias and b[0] != alias:
            continue
        if a[0] != alias:
            a, b = b, a
        frm = f"{a[1]}.{a[2]}"
        to = f"{b[1]}.{b[2]}" if b[0] == alias else f"{b[0]}.{b[1]}.{b[2]}"
        out.append({"from": frm, "to": to, "cardinality": CARD_DEFAULT,
                    "reason": f"過去の分析で{e['count']}回使われています（未登録）"})
    return out[:8]


# ==========================================================================
# ===== 元 importer.py
# Excel / CSV を SQLite に取り込む層。
#
# このアプリで **唯一 DB に書き込む場所**。分析側（db.py）は読み取り専用のまま保つ。
# 書き込みをここに閉じ込めることで、「チャットからDBが書き換わることはない」という
# 保証を壊さずに、DB・テーブルの新規作成を提供する。
#
# 安全のための制約:
#   - 読むファイルは config.IMPORT_DIRS の中にあるものだけ（画面からパスは打たせない）
#   - シンボリックリンクや .. で許可フォルダの外に出ようとしたら拒否
#   - 拡張子・ファイルサイズ・行数の上限あり
#   - 作る .db は config.DATA_DIR の直下のみ。名前も英数字系に正規化する
# ==========================================================================
import re
import sqlite3
import unicodedata
from datetime import datetime
from pathlib import Path

import pandas as pd
import yaml

import config
import reader                    # ファイルを読む部品（別のプロセスでも同じものを使うので別ファイル）

# SQLiteの予約語のうち、テーブル名・列名に使われがちなもの
_RESERVED = {
    "abort", "action", "add", "all", "alter", "and", "as", "asc", "between", "by", "case",
    "check", "column", "commit", "create", "cross", "default", "delete", "desc", "distinct",
    "drop", "else", "end", "escape", "except", "exists", "for", "from", "full", "group",
    "having", "in", "index", "inner", "insert", "into", "is", "join", "key", "left", "like",
    "limit", "not", "null", "offset", "on", "or", "order", "outer", "primary", "references",
    "right", "select", "set", "table", "then", "to", "transaction", "union", "unique",
    "update", "using", "values", "view", "when", "where", "with",
}


class ImportError_(Exception):
    """取り込みに失敗したときに投げる（画面にそのまま出せる日本語メッセージ）。"""


# =============================================================================
# 取り込み元ファイルの列挙（許可フォルダの中だけ）
# =============================================================================

def _read_extra() -> list[str]:
    p = config.IMPORT_DIRS_FILE
    if not p.exists():
        return []
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[importer] 追加フォルダの設定を読めませんでした: {p} ({e})")
        return []
    items = data.get("dirs") if isinstance(data, dict) else data
    return [str(x) for x in (items or []) if str(x).strip()]


def extra_dirs() -> list[Path]:
    """画面から追加されたフォルダ。"""
    return [Path(s).expanduser() for s in _read_extra()]


def configured_dirs() -> list[dict]:
    """許可フォルダの一覧（どこで設定されたかつき）。"""
    out = [{"path": d, "source": "env", "removable": False} for d in config.IMPORT_DIRS]
    for d in extra_dirs():
        out.append({"path": d, "source": "ui", "removable": True})
    return out


def add_dir(raw: str) -> Path:
    """画面からフォルダを追加する。存在と読み取り可否をその場で確かめる。"""
    if not config.IMPORT_DIRS_EDITABLE:
        raise ImportError_("画面からのフォルダ追加は無効化されています（IMPORT_DIRS_EDITABLE）。")
    text = (raw or "").strip().strip('"')
    if not text:
        raise ImportError_("フォルダのパスを入力してください。")
    p = Path(text).expanduser()
    try:
        real = p.resolve(strict=True)
    except OSError:
        raise ImportError_(f"見つかりません: {text}（マウントされているか確認してください）") from None
    if not real.is_dir():
        raise ImportError_(f"フォルダではありません: {real}")
    # ルート直下を丸ごと許可すると、走査が終わらないうえ事故のもとになる
    if real.parent == real:
        raise ImportError_("ドライブ/ファイルシステムのルートは指定できません。"
                           "取り込み用のフォルダを切って指定してください。")
    try:
        next(real.iterdir(), None)
    except PermissionError:
        raise ImportError_(f"読み取り権限がありません: {real}") from None
    except OSError as e:
        raise ImportError_(f"アクセスできません: {real}（{e.strerror or e}）") from None

    current = _read_extra()
    if any(Path(s).expanduser().resolve() == real for s in current
           if Path(s).expanduser().exists()):
        raise ImportError_("そのフォルダは既に登録されています。")
    if any(d.resolve() == real for d in config.IMPORT_DIRS if d.exists()):
        raise ImportError_("env の IMPORT_DIRS に既に入っています。")

    # 読む（_read_extra）→足す→書くを1本にする。鍵の外でやると、2人が同時に
    # 足したときに片方のフォルダが消える
    with _settings_file_lock:
        current = _read_extra()
        if str(real) in current:
            return real
        current.append(str(real))
        _write_extra(current)
    return real


def remove_dir(raw: str) -> bool:
    if not config.IMPORT_DIRS_EDITABLE:
        raise ImportError_("画面からのフォルダ変更は無効化されています。")
    with _settings_file_lock:          # 読む→外す→書くを1本にする
        current = _read_extra()
        left = [s for s in current if s != raw]
        if len(left) == len(current):
            return False
        _write_extra(left)
    return True


def _write_extra(items: list[str]) -> None:
    p = config.IMPORT_DIRS_FILE
    config.write_text_atomic(p, yaml.safe_dump({"dirs": items}, allow_unicode=True, sort_keys=False))


def allowed_dirs() -> list[Path]:
    """実際に読み込みを許可するフォルダ（env + 画面から追加した分）。"""
    out, seen = [], set()
    for d in list(config.IMPORT_DIRS) + extra_dirs():
        try:
            real = d.resolve()
        except OSError:
            continue
        if real not in seen:
            seen.add(real)
            out.append(real)
    return out


def dir_status() -> list[dict]:
    """許可フォルダごとの状態。

    本番ではネットワークマウント（/mnt/... など）を指すため、
    「ファイルが無い」のか「マウントされていない・権限がない」のかを
    画面で切り分けられるようにする。
    """
    rows = []
    for entry in configured_dirs():
        d = entry["path"]
        info = {"設定値": str(d), "実際のパス": "", "状態": "", "ok": False,
                "source": entry["source"], "removable": entry["removable"]}
        try:
            real = d.resolve()
            info["実際のパス"] = str(real)
            if not real.exists():
                info["状態"] = "見つかりません（マウントされていない可能性があります）"
            elif not real.is_dir():
                info["状態"] = "フォルダではありません"
            else:
                next(real.iterdir(), None)      # 読めるかどうかを実際に試す
                info["状態"] = "利用できます"
                info["ok"] = True
        except PermissionError:
            info["状態"] = "読み取り権限がありません"
        except OSError as e:
            info["状態"] = f"アクセスできません（{e.strerror or e}）"
        rows.append(info)
    return rows


def _importer_walk(root: Path, depth: int = 0, only_supported: bool = True):
    """root 以下を走査する。depth=0 なら階層の制限なし。

    権限の無いフォルダは黙って飛ばす（共有フォルダには必ずあるため、
    そこで止まると他のファイルまで見えなくなる）。

    only_supported=False にすると拡張子で絞らない。「何が置いてあるか」を
    調べる用で、読み込みの可否は別に判断する。
    """
    stack = [(root, 0)]
    seen_dirs: set = set()
    while stack:
        cur, level = stack.pop()
        try:
            real = cur.resolve()
            if real in seen_dirs:        # リンクの輪でぐるぐる回らないように
                continue
            seen_dirs.add(real)
            entries = list(cur.iterdir())
        except OSError:
            continue
        for p in entries:
            try:
                if p.is_dir():
                    if not depth or level < depth:
                        stack.append((p, level + 1))
                elif is_noise(p.name):
                    continue
                elif not only_supported or p.suffix.lower() in config.IMPORT_EXTENSIONS:
                    yield p
            except OSError:
                continue


def is_noise(name: str) -> bool:
    """Windows共有フォルダに必ず混ざる、開いても意味の無いファイル。

    ~$売上.xlsx … Excelで開いている間だけできるロックファイル（開くと壊れて見える）
    .DS_Store / desktop.ini / Thumbs.db … OSが勝手に作るもの
    """
    low = name.lower()
    return (name.startswith("~$") or name.startswith(".")
            or low in ("desktop.ini", "thumbs.db"))


def is_allowed(path: Path) -> bool:
    """許可フォルダの中にある実ファイルかどうか（.. やリンク経由の脱出を防ぐ）。"""
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not real.is_file() or is_noise(real.name):
        return False
    # 拡張子は大小を無視する（Windows側では .CSV と .csv が混在しうる）
    if real.suffix.lower() not in config.IMPORT_EXTENSIONS:
        return False
    return any(real == d or d in real.parents for d in allowed_dirs())


def is_within_allowed(path: Path) -> bool:
    """許可フォルダの中にある実ファイルか（拡張子は問わない）。

    is_allowed() は「取り込めるファイルか」まで見るので拡張子で弾く。
    こちらは置き場所だけを見る。何が置いてあるかを一覧するためのもので、
    「読んでよいか」は呼び出し側が別に判断すること。
    """
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not real.is_file() or is_noise(real.name):
        return False
    return any(real == d or d in real.parents for d in allowed_dirs())


def list_all_files(depth: int | None = None, limit: int | None = None) -> list[Path]:
    """許可フォルダ配下のファイル（拡張子を問わない）。調査用。

    depth を渡さなければ config.IMPORT_SCAN_DEPTH（既定 0 = 無制限）に従う。
    0 は「無制限」という意味のある値なので、未指定は None で区別する。
    """
    depth = config.IMPORT_SCAN_DEPTH if depth is None else depth
    cap = limit or config.IMPORT_MAX_FILES
    seen: set = set()
    found: list[Path] = []
    for d in allowed_dirs():
        try:
            if not d.is_dir():
                continue
        except OSError:
            continue
        for p in _importer_walk(d, depth, only_supported=False):
            try:
                real = p.resolve()
            except OSError:
                continue
            if real in seen:
                continue
            seen.add(real)
            found.append(real)
            if len(found) >= cap:
                return sorted(found)
    return sorted(found)


def display_name(path: Path) -> str:
    """画面に出す相対パス（許可フォルダからの位置）。"""
    for d in allowed_dirs():
        try:
            return str(path.relative_to(d))
        except ValueError:
            continue
    return path.name


def is_allowed_dir(path: Path) -> bool:
    """許可フォルダ自身か、その配下のフォルダか。"""
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not real.is_dir():
        return False
    return any(real == d or d in real.parents for d in allowed_dirs())


def browse(path: str | None = None) -> dict:
    """フォルダの中身を1階層ぶん返す（エクスプローラ風の画面用）。

    path を省略すると許可フォルダの一覧を返す。
    許可フォルダの外は、パスを直接渡されても開かない。
    """
    roots = allowed_dirs()
    if not path:
        return {
            "path": "", "label": "取り込み元フォルダ", "parent": None,
            "dirs": [{"path": str(d), "name": str(d)} for d in roots if d.is_dir()],
            "files": [], "crumbs": [],
        }

    here = Path(path)
    if not is_allowed_dir(here):
        raise ImportError_("そのフォルダは開けません（許可されたフォルダの外です）。")
    here = here.resolve()

    dirs, files = [], []
    try:
        for p in sorted(here.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                if p.is_dir():
                    if not is_noise(p.name):
                        dirs.append({"path": str(p), "name": p.name})
                elif p.suffix.lower() in config.IMPORT_EXTENSIONS and not is_noise(p.name):
                    files.append({"path": str(p), "name": p.name,
                                  "size": p.stat().st_size,
                                  "mtime": datetime.fromtimestamp(
                                      p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")})
            except OSError:
                continue
    except PermissionError:
        raise ImportError_(f"読み取り権限がありません: {here}") from None
    except OSError as e:
        raise ImportError_(f"開けませんでした: {here}（{e.strerror or e}）") from None

    # パンくず。許可フォルダより上には遡らせない
    root = next((d for d in roots if here == d or d in here.parents), None)
    crumbs, cur = [], here
    while root is not None and cur != root:
        crumbs.append({"path": str(cur), "name": cur.name})
        cur = cur.parent
    crumbs.append({"path": str(root), "name": str(root)})
    crumbs.reverse()
    parent = str(here.parent) if (root is not None and here != root) else ""
    return {"path": str(here), "label": here.name or str(here), "parent": parent,
            "dirs": dirs, "files": files, "crumbs": crumbs}


def check_readable(path: Path) -> None:
    if not is_allowed(path):
        raise ImportError_("許可されたフォルダの中のファイルではありません。")
    mb = path.stat().st_size / (1024 * 1024)
    if mb > config.IMPORT_MAX_FILE_MB:
        raise ImportError_(
            f"ファイルが大きすぎます（{mb:.1f}MB / 上限 {config.IMPORT_MAX_FILE_MB}MB）。")


# =============================================================================
# 読み込み
# =============================================================================

def sheet_names(path: Path) -> list[str]:
    """Excelのシート名。CSVなら空リスト。"""
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return []
    check_readable(path)
    return _sheet_names_of(path)


def _sheet_names_of(src) -> list[str]:
    try:
        import openpyxl
        wb = openpyxl.load_workbook(src, read_only=True, data_only=True)
        try:
            return list(wb.sheetnames)
        finally:
            wb.close()
    except Exception as e:
        raise ImportError_(f"Excelを開けませんでした: {e}") from e


# CSVの文字コード。上から順に試す（一覧は読む部品の側に置き、ここでも同じものを使う）。
CSV_ENCODINGS = reader.CSV_ENCODINGS


# --- アップロードされたファイル（サーバのフォルダには置かない） --------------------

def check_upload(data: bytes, filename: str, trusted: bool = False) -> str:
    """アップロードの受け入れ判定。戻り値は正規化した拡張子。

    trusted は「サーバ側の処理（スクレイピング）が作ったファイル」の印。
    利用者のPCから来たものではないので IMPORT_ALLOW_UPLOAD の制限は掛けない
    （形式とサイズの点検は同じ）。
    """
    if not trusted and not config.IMPORT_ALLOW_UPLOAD:
        raise ImportError_("アップロードからの取り込みは無効化されています（IMPORT_ALLOW_UPLOAD）。")
    ext = Path(filename or "").suffix.lower()
    if ext not in config.IMPORT_EXTENSIONS:
        raise ImportError_(
            f"扱えない形式です（{ext or '拡張子なし'}）。{'、'.join(config.IMPORT_EXTENSIONS)} のみ対応です。")
    mb = len(data) / (1024 * 1024)
    if mb > config.IMPORT_MAX_FILE_MB:
        raise ImportError_(
            f"ファイルが大きすぎます（{mb:.1f}MB / 上限 {config.IMPORT_MAX_FILE_MB}MB）。")
    return ext


def upload_sheet_names(data: bytes, filename: str, trusted: bool = False) -> list[str]:
    if check_upload(data, filename, trusted) not in (".xlsx", ".xlsm"):
        return []
    import io
    return _sheet_names_of(io.BytesIO(data))


def read_upload(data: bytes, filename: str, sheet: str | None = None, header_row: int = 0,
                delimiter: str | None = None, nrows: int | None = None,
                trusted: bool = False) -> pd.DataFrame:
    """アップロードされたバイト列を DataFrame として読む。ディスクには書かない。"""
    import io
    ext = check_upload(data, filename, trusted)
    try:
        if ext in (".xlsx", ".xlsm"):
            return pd.read_excel(io.BytesIO(data), sheet_name=sheet or 0,
                                 header=header_row, nrows=nrows, dtype=object)
        sep = delimiter if delimiter else ("\t" if ext == ".tsv" else None)
        last = None
        for enc in CSV_ENCODINGS:
            try:
                return pd.read_csv(io.BytesIO(data), header=header_row, nrows=nrows,
                                   dtype=object, sep=sep, engine="python", encoding=enc)
            except UnicodeDecodeError as e:
                last = e
        raise ImportError_(
            "文字コードを判定できませんでした。UTF-8 か Shift_JIS で保存し直してください。"
            f"（{last}）")
    except ImportError_:
        raise
    except Exception as e:
        raise ImportError_(f"ファイルを読めませんでした: {e}") from e


# --- Webスクレイピング（scrapers/ の .py を実行して、出来たファイルを読む） ----------
#
# 取り込み元が「サーバ上のファイル」ではなく「プログラムが取りに行く先」の場合。
# 管理者が scrapers/ に置いた Python ファイルを別プロセスで実行し、一時フォルダに
# 出来た Excel/CSV をメモリに読んだうえで、フォルダごと消す（取得したファイルは
# サーバに残さない。残るのは表に入れた中身だけ）。
#
# スクリプトの約束は1つ: fetch(out_dir) を定義し、out_dir にファイルを書くこと。
# 実行できるのは scrapers/ 直下の .py だけ。パスは受け取らず名前で選ぶ。
# サーバ上で任意のコードが動く操作なので、呼び出し側は必ず管理者に限ること。

SCRAPER_TIMEOUT_MIN_SEC = 10
SCRAPER_TIMEOUT_MAX_SEC = 3600
SCRAPER_INTERVAL_MAX_MIN = 10080

# 別プロセスで動かす側のコード。スクリプトを読み込んで fetch(out_dir) を呼ぶだけ。
_SCRAPER_RUNNER = """
import pathlib, runpy, sys
script, out = sys.argv[1], pathlib.Path(sys.argv[2])
sys.path.insert(0, str(pathlib.Path(script).parent))
ns = runpy.run_path(script, run_name="__scraper__")
fetch = ns.get("fetch")
if not callable(fetch):
    sys.stderr.write("fetch(out_dir) が定義されていません。\\n")
    sys.exit(3)
fetch(out)
"""


def scraper_dir() -> Path:
    return config.SCRAPER_DIR


def list_scrapers() -> list[dict]:
    """scrapers/ 直下の .py。先頭が _ のものは部品扱いで出さない。"""
    d = scraper_dir()
    try:
        if not d.is_dir():
            return []
        out = []
        for p in sorted(d.iterdir()):
            if (p.suffix.lower() != ".py" or p.name.startswith(("_", "."))
                    or not p.is_file()):
                continue
            st = p.stat()
            out.append({"name": p.name, "size": st.st_size,
                        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
        return out
    except OSError:
        return []


def scraper_path(name: str) -> Path:
    """名前から実ファイルへ。scrapers/ 直下の .py 以外は断る（.. やリンク経由も）。"""
    name = str(name or "").strip()
    if (not name or name != Path(name).name or not name.lower().endswith(".py")
            or name.startswith(("_", "."))):
        raise ImportError_("スクレイピングのスクリプトは scrapers/ 直下の .py から選んでください。")
    d = scraper_dir()
    try:
        real = (d / name).resolve(strict=True)
        if real.parent != d.resolve() or not real.is_file():
            raise OSError
    except (OSError, RuntimeError):
        raise ImportError_(f"スクリプト {name} が scrapers/ に見つかりません。") from None
    return real


def scrape_defaults() -> tuple[int, int]:
    """既定のタイムアウト（秒）と最小間隔（分）。env の値を許される範囲に収める。

    env に範囲外の値が書かれていると、画面の「試す」や登録がその既定値ごと
    断られて、画面からは直しようがなくなる。ここで丸めておく。
    """
    t = max(SCRAPER_TIMEOUT_MIN_SEC, min(int(config.SCRAPER_TIMEOUT_SEC), SCRAPER_TIMEOUT_MAX_SEC))
    m = max(0, min(int(config.SCRAPER_MIN_INTERVAL_MIN), SCRAPER_INTERVAL_MAX_MIN))
    return t, m


def _scraper_group_kwargs() -> dict:
    """子プロセスを「まとめて止められる」形で起こすための引数。"""
    import subprocess
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kill_tree(proc) -> None:
    """時間切れのとき、スクリプトが起こした孫プロセス（ブラウザなど）ごと止める。"""
    import signal
    import subprocess
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=15)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        pass
    for step in (proc.kill, lambda: proc.wait(timeout=10)):
        try:
            step()
        except Exception:
            pass


def _scraper_tail(*chunks, limit: int = 1500) -> str:
    """スクリプトの出力の末尾。失敗の理由を管理者に見せるためのもの。"""
    parts = []
    for c in chunks:
        if isinstance(c, bytes):
            c = c.decode("utf-8", errors="replace")
        if c and str(c).strip():
            parts.append(str(c).strip())
    text = "\n".join(parts)
    if not text:
        return ""
    if len(text) > limit:
        text = "…" + text[-limit:]
    return "\n--- スクリプトの出力 ---\n" + text


def run_scraper(name: str, timeout_sec: int | None = None) -> dict:
    """スクリプトを別プロセスで実行し、出来たファイルをメモリに読んで返す。

    戻り値: {"files": [{"name", "data": bytes, "sheets": [...]}], "seconds": float, "log": str}
    出来たファイルはこの関数を抜ける前に一時フォルダごと消す。
    失敗（エラー終了・時間切れ・ファイルが出ない）は ImportError_ で、
    スクリプトの出力の末尾を添えて投げる。
    """
    import io
    import os
    import shutil
    import subprocess
    import sys
    import tempfile
    import time

    script = scraper_path(name)
    timeout = int(timeout_sec or config.SCRAPER_TIMEOUT_SEC)
    timeout = max(SCRAPER_TIMEOUT_MIN_SEC, min(timeout, SCRAPER_TIMEOUT_MAX_SEC))
    out_dir = Path(tempfile.mkdtemp(prefix="scrape_"))
    started = datetime.now()
    try:
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
        # 出力はパイプでなくファイルに受ける。パイプだと、スクリプトが起こした孫プロセス
        # （ブラウザなど）が握ったままになり、時間切れで子を止めても戻ってこない（Windows）
        log_out, log_err = out_dir / "_stdout.log", out_dir / "_stderr.log"
        with log_out.open("w+b") as fo, log_err.open("w+b") as fe:
            proc = subprocess.Popen(
                [sys.executable, "-c", _SCRAPER_RUNNER, str(script), str(out_dir)],
                cwd=str(out_dir), env=env, stdin=subprocess.DEVNULL, stdout=fo, stderr=fe,
                **_scraper_group_kwargs())
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)               # 孫ごと止める。止めないと一時フォルダも消せない
                rc = None
            fo.seek(0)
            fe.seek(0)
            out_text = fo.read().decode("utf-8", "replace")
            err_text = fe.read().decode("utf-8", "replace")
        log = _scraper_tail(out_text, err_text)
        if rc is None:
            raise ImportError_(
                f"{name} が {timeout} 秒以内に終わりませんでした（時間切れ）。"
                "相手サイトが遅いか、待ち続ける処理があります。"
                "タイムアウトを延ばすか、スクリプトを見直してください。" + log)
        if rc != 0:
            raise ImportError_(
                f"{name} がエラーで終了しました（終了コード {rc}）。{log}")
        files = []
        for p in sorted(out_dir.rglob("*")):
            if (not p.is_file() or is_noise(p.name)
                    or p.suffix.lower() not in config.IMPORT_EXTENSIONS):
                continue
            data = p.read_bytes()
            mb = len(data) / (1024 * 1024)
            if mb > config.IMPORT_MAX_FILE_MB:
                raise ImportError_(
                    f"{p.name} が大きすぎます（{mb:.1f}MB / 上限 {config.IMPORT_MAX_FILE_MB}MB）。")
            sheets = (_sheet_names_of(io.BytesIO(data))
                      if p.suffix.lower() in (".xlsx", ".xlsm") else [])
            files.append({"name": p.name, "data": data, "sheets": sheets})
        if not files:
            raise ImportError_(
                f"{name} は正常に終わりましたが、取り込めるファイル"
                f"（{'、'.join(config.IMPORT_EXTENSIONS)}）が出来ていません。"
                "fetch(out_dir) が out_dir にファイルを書いているか確認してください。" + log)
        return {"files": files, "log": log,
                "seconds": round((datetime.now() - started).total_seconds(), 1)}
    finally:
        # 取得したファイルはサーバに残さない（成功・失敗によらず）。
        # 止めた直後は孫プロセスがまだ手を離していないことがあるので、少し待って再試行する
        for wait in (0, 0.5, 2):
            if wait:
                time.sleep(wait)
            shutil.rmtree(out_dir, ignore_errors=True)
            if not out_dir.exists():
                break
        else:
            # 3回とも消せなかった（取得したプログラムがまだファイルを掴んでいる等）。
            # 黙って残すと、取得したファイルがサーバに溜まっていくので、ログに残す
            print(f"[scraper] 取得用の一時フォルダを消せませんでした（手で消してください）: {out_dir}")


# --- 出力先フォルダ（作ったファイルを、サーバ上の決まった場所にも置く） ----------------
#
# ファイルは普段ブラウザでダウンロードするだけだが、共有フォルダに置きたい場面がある。
# 管理者が出力先を1つ決め、利用者が「フォルダに出力して」と頼んだときだけ、
#   出力先 / <利用者名> / <ファイル名>
# へ書く。利用者名のフォルダは無ければ作り、あればそのまま使う。
# 書く先はこの形に固定し、利用者にもAIにもパスは指定させない。

_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _read_output_setting() -> dict:
    p = config.OUTPUT_DIR_FILE
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as e:
        print(f"[importer] 出力先の設定を読めませんでした: {p} ({e})")
        return {}
    return data if isinstance(data, dict) else {}


def output_dir() -> Path | None:
    """出力先フォルダ。画面で保存した値 > env の OUTPUT_DIR。未設定なら None。"""
    saved = _read_output_setting()
    raw = str(saved.get("path") if "path" in saved else config.OUTPUT_DIR or "").strip()
    return Path(raw).expanduser() if raw else None


def check_output_dir(path) -> tuple[bool, str]:
    """出力先として使えるか。(可否, 理由)。書けるかは実際に小さなファイルを作って確かめる。"""
    p = Path(str(path or "")).expanduser()
    if not str(path or "").strip():
        return False, "未設定です。"
    if not p.is_absolute():
        return False, "絶対パスで指定してください（例: \\\\server\\share\\出力 や /mnt/out）。"
    try:
        real = p.resolve()
    except OSError as e:
        return False, f"パスを解決できません: {e}"
    for guarded in (config.DATA_DIR, config.BASE_DIR):
        g_ = Path(guarded).resolve()
        if real == g_ or g_ in real.parents or real in g_.parents:
            return False, (f"アプリのフォルダ（{Path(config.BASE_DIR).resolve()}）とデータのフォルダの中、"
                           "およびその親フォルダは指定できません（更新やバックアップで消えたり、"
                           "取り込みの対象になったりするため）。アプリの外に出力用のフォルダを作って"
                           "指定してください（例: C:\\Users\\<名前>\\Desktop\\出力、\\\\server\\share\\出力）。")
    if not real.is_dir():
        return False, "フォルダがありません（共有のマウントや綴りを確認してください）。"
    # 並列に動くロボットが同時に確認しても名前が重ならないように（pid だけだと同じ名前になり、
    # 片方の消す動作がもう片方の書き込みを壊して「権限が無い」と誤って断る）
    probe = real / f".書き込み確認_{os.getpid()}_{threading.get_ident()}_{uuid.uuid4().hex[:6]}.tmp"
    try:
        probe.write_bytes(b"ok")
    except OSError as e:
        return False, f"書き込めません（権限を確認してください）: {e}"
    finally:
        # 確認用のファイルは必ず片づける。消すのに失敗しても「書けない」とは言わない
        # （書き込み自体はできている。ウイルス対策ソフトが一瞬掴んでいる等で起きる）
        try:
            probe.unlink(missing_ok=True)
        except OSError as e:
            print(f"[output] 書き込み確認用のファイルを消せませんでした: {probe} ({e})")
    return True, "使えます。"


def output_dir_status() -> dict:
    """画面に出す状態。{path, ok, message, source}"""
    saved = _read_output_setting()
    if "path" in saved:
        source = "画面"
    elif config.OUTPUT_DIR:
        source = "env"
    else:
        source = ""
    d = output_dir()
    if d is None:
        return {"path": "", "ok": False, "message": "未設定（ダウンロードだけ使えます）", "source": source}
    ok, msg = check_output_dir(d)
    return {"path": str(d), "ok": ok, "message": msg, "source": source}


def save_output_dir(path: str, user: str | None = None) -> dict:
    """出力先を保存する。空文字は「使わない」。"""
    with _settings_file_lock:           # 他の決めごとの保存と重ならないように
        return _save_output_dir_locked(path, user)


def _save_output_dir_locked(path: str, user: str | None = None) -> dict:
    path = str(path or "").strip()
    if path:
        ok, msg = check_output_dir(path)
        if not ok:
            raise ImportError_(msg)
    p = config.OUTPUT_DIR_FILE
    config.write_text_atomic(p, yaml.safe_dump({"path": path, "updated_by": user or "",
                                                "updated_at": datetime.now().isoformat(timespec="seconds")},
                                               allow_unicode=True, sort_keys=False))
    return output_dir_status()


def user_folder_name(user) -> str:
    """利用者名をフォルダ名にする。日本語はそのまま、パスに使えない文字だけ _ に。"""
    name = str(getattr(user, "username", None) or user or "").strip()
    name = _BAD_NAME_CHARS.sub("_", name).strip().strip(".")[:64]
    return name or "_"


#: ファイル名の末尾に付く日時（safe_filename が付ける _20260912_1005 と、日付だけの形）
_STAMP_RE = re.compile(r"[_-]\d{8}[_-]\d{4}(?=\.[^.]+$)|[_-]\d{8}(?=\.[^.]+$)")


def save_to_user_folder(user, filename: str, data: bytes, *, stamp: bool = True,
                        overwrite: bool = False) -> tuple[Path, bool]:
    """出力先 / 利用者名 / ファイル名 に書いて、(パス, 前のファイルを置き換えたか) を返す。

    stamp=False なら名前の末尾の日時を外して置く（毎回同じ名前になる）。
    overwrite=True なら同じ名前があれば置き換え、False なら _2, _3 を付けて残す。
    利用者名のフォルダは無ければ作る（あればそのまま）。書く先は必ずこの形で、外には出ない。
    """
    base = output_dir()
    if base is None:
        raise ImportError_("出力先フォルダが設定されていません"
                           "（管理者がデータカタログ → 出力の画面で設定します）。")
    ok, msg = check_output_dir(base)
    if not ok:
        raise ImportError_(f"出力先フォルダに書けません: {msg}")
    folder = base.resolve() / user_folder_name(user)
    folder.mkdir(exist_ok=True)
    safe = _BAD_NAME_CHARS.sub("_", str(filename or "")).strip().strip(".") or "file"
    if not stamp:
        safe = _STAMP_RE.sub("", safe) or safe
    stem, ext = os.path.splitext(safe)
    target = folder / safe
    replaced = False
    if target.exists():
        if overwrite:
            replaced = True
        else:
            n = 2
            while target.exists():
                target = folder / f"{stem}_{n}{ext}"
                n += 1
    # 同じ利用者の2本のロボットが同時に同じ名前で出しても一時ファイルが重ならないように
    tmp = folder / f"{safe}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    tmp.write_bytes(data)
    config.replace_atomic(tmp, target)
    return target, replaced


# 画面に出す区切り文字の選択肢（.txt は区切りがまちまちなので選べるようにする）
DELIMITERS = {
    "自動判定": None,
    "カンマ ( , )": ",",
    "タブ": "\t",
    "パイプ ( | )": "|",
    "セミコロン ( ; )": ";",
    "空白（連続もまとめる）": r"\s+",
}


def _explain_read_error(e: Exception, path: Path, sheet: str | None) -> str:
    """pandas / OS の例外を、管理者がそのまま対処できる日本語にする。

    定期取り込みの失敗はメール・⚠マーク・AIの注記にこの文がそのまま載るので、
    'No columns to parse from file' のような英語のままでは何をすればよいか分からない。
    """
    name = path.name
    if isinstance(e, PermissionError):
        return (f"{name} を開けません。他のプログラム（Excel など）で開かれているか、"
                "読み取り権限がありません。閉じてから、次回の実行を待つか「今すぐ更新」してください。")
    if isinstance(e, FileNotFoundError):
        return f"{name} が見つかりません（移動・削除された可能性）。"
    msg = str(e)
    if "No columns to parse" in msg or isinstance(e, pd.errors.EmptyDataError):
        return f"{name} の中身が空です（0バイト、または見出し行がありません）。"
    if "Worksheet named" in msg or "Worksheet index" in msg:
        try:
            names = _sheet_names_of(path)
            have = "、".join(names) if names else "（なし）"
        except Exception:
            have = "（不明）"
        return (f"シート「{sheet}」が {name} にありません（シート名が変わった可能性）。"
                f"いまあるシート: {have}。設定のシートを直してください。")
    if "BadZipFile" in type(e).__name__ or "not a zip file" in msg.lower() or "File is not a zip file" in msg:
        return (f"{name} を Excel ファイルとして開けません（壊れているか、拡張子だけ .xlsx の別形式）。"
                "Excel で開いて保存し直してください。")
    if isinstance(e, pd.errors.ParserError):
        return f"{name} を表として読めませんでした（行ごとの列数が揃っていない等）: {msg}"
    return f"{name} を読めませんでした: {msg}"


def read_table(path: Path, sheet: str | None = None, header_row: int = 0,
               encoding: str | None = None, nrows: int | None = None,
               delimiter: str | None = None) -> pd.DataFrame:
    """ファイルを DataFrame として読む。

    header_row は0始まり。見出しが2行目にあるなら 1 を渡す。
    delimiter は CSV/TSV/TXT 用。None なら .tsv はタブ、それ以外は自動判定。
    読む中身は reader.read_frame（別のプロセスで先に読むときも同じものを通るので、
    どこで読んでも取り込まれる中身は同じ）。ここは許可の確認と、理由の言い換えを受け持つ。
    """
    check_readable(path)
    try:
        return reader.read_frame(path, sheet=sheet, header_row=header_row, encoding=encoding,
                                 nrows=nrows, delimiter=delimiter)
    except reader.ReadError as e:
        raise ImportError_(str(e)) from e
    except Exception as e:
        raise ImportError_(_explain_read_error(e, path, sheet)) from e


#: 読む用のプロセスの集まり（reader.Pool）。最初に使うときに作る。プロセスそのものは、
#: 書き換わったファイルが複数あると分かったときに初めて起動する。
_read_pool = None
_read_pool_guard = threading.Lock()


def read_pool():
    """読む用のプロセスの集まり。使わない設定（config.IMPORT_READ_PARALLEL が 0）なら None。

    数は CPU の数 − 1 までにする（アプリ本体の分を1つ残す。CPU が1つなら使わない）。
    設定が途中で変わったら、前の集まりを閉じて作り直す。
    """
    global _read_pool
    try:
        size = max(0, min(int(config.IMPORT_READ_PARALLEL or 0), (os.cpu_count() or 1) - 1))
        idle = max(0.0, float(config.IMPORT_READ_IDLE_SEC or 0))
    except (TypeError, ValueError):
        size, idle = 0, 0.0
    with _read_pool_guard:
        cur = _read_pool
        if cur is not None and (cur.size, cur.idle_sec) != (size, idle):
            cur.close()
            cur = _read_pool = None
        if cur is None and size > 0:
            import atexit
            cur = _read_pool = reader.Pool(size, idle)
            atexit.register(cur.close)      # アプリが終わるときに、読む用のプロセスも終わらせる
        return cur


# =============================================================================
# 名前と型の正規化
# =============================================================================

def safe_name(name: str, fallback: str = "col", *, table: bool = False) -> str:
    """SQLiteで扱いやすい識別子にする（日本語はそのまま残す）。

    記号と空白を _ にし、数字始まり・予約語・空文字を避ける。

    table=True のときは「まとまり__表名」の __ を残す。このアプリは表名の
    接頭辞（__ の手前）でまとまりを作るので、ここで _ に潰してしまうと
    取り込み画面からはまとまりに入る表を1つも作れなくなる。
    """
    s = unicodedata.normalize("NFKC", str(name)).strip()
    s = re.sub(r"[^\w]", "_", s, flags=re.UNICODE)   # \w は日本語も含む
    s = re.sub(r"_{2,}", "__", s) if table else re.sub(r"_+", "_", s)
    s = s.strip("_")
    if not s:
        return fallback
    if s[0].isdigit():
        s = "_" + s
    if s.lower() in _RESERVED:
        s = s + "_"
    return s[:64]


def unique_names(names: list[str]) -> list[str]:
    """列名の重複を _2, _3 … で解消する。"""
    out, used = [], {}
    for i, n in enumerate(names):
        base = safe_name(n, fallback=f"col{i + 1}")
        if base in used:
            used[base] += 1
            base = f"{base}_{used[base]}"
        else:
            used[base] = 1
        out.append(base)
    return out


def _looks_like_code(values: pd.Series) -> bool:
    """数値に見えるが、実際は「コード」なので文字列で持つべきか。

    郵便番号 0123、電話番号 08012345678、製品コード 007 のような列は
    全部が数字なので数値と判定できてしまう。しかし INTEGER にすると
    先頭のゼロが落ち（'0123' → 123）、桁数も同一性も永久に失われる。
    元の文字列に戻せない値が1つでもあれば、その列はコードとみなす。
    """
    for v in values:
        text = str(v).strip()
        if not text:
            continue
        # 先頭ゼロ（"0" 単独は除く）。これだけで数値化は不可逆になる
        if len(text) > 1 and text[0] == "0" and text[1] not in ".,":
            return True
        # 往復して元に戻らないもの（前後の + や桁区切り、全角数字など）
        try:
            if str(int(text)) != text:
                return True
        except (TypeError, ValueError):
            return True
    return False


def infer_type(series: pd.Series) -> str:
    """列の中身から SQLite の型を決める（判断できなければ TEXT）。"""
    s = series.dropna()
    s = s[s.astype(str).str.strip() != ""]
    if s.empty:
        return "TEXT"
    num = pd.to_numeric(s, errors="coerce")
    if num.notna().all():
        # 小数点を含まず整数で表せるなら INTEGER
        if (num == num.round()).all() and num.abs().max() < 2 ** 63:
            # ただし「数字だけのコード」は TEXT のまま持つ（先頭ゼロを守る）
            return "TEXT" if _looks_like_code(s) else "INTEGER"
        return "REAL"
    return "TEXT"


def plan_columns(df: pd.DataFrame) -> list[dict]:
    """列ごとの「元の名前 / 使う名前 / 型」の一覧を作る。"""
    names = unique_names([str(c) for c in df.columns])
    return [{"元の列名": str(orig), "列名": name, "型": infer_type(df[orig])}
            for orig, name in zip(df.columns, names)]


#: 列の型として使えるもの。取り込み画面の型の欄もこの3つだけを選ばせる（infer_type が返すのもこの3つ）。
COLUMN_TYPES = ("TEXT", "INTEGER", "REAL")


def column_type(value) -> str:
    """列の型の指定を、決まった綴り（TEXT / INTEGER / REAL）にして返す。使えない指定なら ""。

    大文字小文字と前後の空白は寛容に読む（"text"・" Integer " も通す）。
    """
    t = value.strip().upper() if isinstance(value, str) else ""
    return t if t in COLUMN_TYPES else ""


def check_column_types(columns: list[dict], saved: bool = False) -> None:
    """列の型を決まった綴りにそろえる（columns をその場で書き換える）。使えない型があれば止める。

    型の文字は CREATE TABLE の文にそのまま入る。確かめずに通すと、
      ・知らない型（例: 文字列）は SQLite が数値寄りの列として扱い、"007" が 7 に変わって保存される
      ・制約や別の列など、SQL の断片を書けてしまう
    なので、決まった3種類以外は表を作る前に断る。画面は選択肢でしか選べないが、
    API を直接叩かれた場合と、登録済みの設定に知らない型が入っていた場合を守る。

    知らない型を TEXT に読み替えて通すことはしない。登録済みの設定（saved=True）でそうすると、
    それまで数として入っていた列が黙って文字の列に変わり、その表を使う比較や集計の結果が変わる。
    止めれば表は前の内容のまま残り、設定の一覧に理由が出るので、設定を作り直してもらえる
    （列が足りないときなど、設定とファイルが合わないときの扱いと同じ）。
    """
    bad = []
    for c in columns:
        t = column_type(c.get("型"))
        if t:
            c["型"] = t
            continue
        shown = str(c.get("型") if c.get("型") is not None else "").strip()[:30] or "（空）"
        bad.append(f"列「{c.get('列名')}」の型「{shown}」")
    if bad:
        raise ImportError_(
            "、".join(bad) + "は使えません。"
            "型は TEXT（文字）・INTEGER（整数）・REAL（小数）のどれかにしてください。"
            + ("取り込み画面で開き直して、設定を作り直してください。" if saved else ""))


def _cast(series: pd.Series, sqlite_type: str):
    """SQLiteに渡せる素のPython値（int / float / str / None）に揃える。

    numpy の int64 などをそのまま渡すと、sqlite3 がバッファとみなして
    BLOB で保存してしまう（数値として比較も集計もできなくなる）。
    """
    if sqlite_type == "INTEGER":
        num = pd.to_numeric(series, errors="coerce")
        return num.map(lambda v: None if pd.isna(v) else int(v))
    if sqlite_type == "REAL":
        num = pd.to_numeric(series, errors="coerce")
        return num.map(lambda v: None if pd.isna(v) else float(v))
    return series.map(lambda v: None if v is None or pd.isna(v) else str(v))


def _column_of(df: pd.DataFrame, name):
    """元ファイルの列を取り出す。見出しが数値や日付のセルでも引けるようにする。

    下見（plan_columns）は見出しを文字にして画面へ返すが、本番の読み込みでは
    pandas の列名が数値の 2024 のままなので、"2024" では見つからず
    KeyError で 500 になっていた（メッセージも「取り込みに失敗しました: '2024'」）。
    """
    if name in df.columns:
        return df[name]
    key = str(name)
    for col in df.columns:
        if str(col) == key:
            return df[col]
    raise ImportError_(
        f"元のファイルに列 '{name}' がありません。"
        "区切り文字・見出し行・シートの指定が変わっていないか確認してください。"
        f"（いまの見出し: {'、'.join(str(c) for c in list(df.columns)[:10])}）")


def prepare_frame(df: pd.DataFrame, columns: list[dict]):
    """型を当てはめた DataFrame と、型を変えた列の説明の一覧を返す。

    型は先頭数千行から推定するので、後ろの行に想定と違う値が混ざることがある。
    そのまま当てはめると値が黙って変わるので、ここで型の方を広げて必ず知らせる。

      ・数値にできない値がある      → TEXT にする（数値にすると NULL で消える）
      ・整数のはずが小数が混ざる    → REAL にする（int() は 2.7 を 2 に切り捨てる）
    """
    out, degraded = {}, []
    for c in columns:
        src = _column_of(df, c["元の列名"])
        if c["型"] in ("INTEGER", "REAL"):
            num = pd.to_numeric(src, errors="coerce")
            filled = src.notna() & (src.astype(str).str.strip() != "")
            if bool((filled & num.isna()).any()):
                c["型"] = "TEXT"
                degraded.append(f'{c["列名"]}: 文字として保存（数値にできない値があった）')
            elif c["型"] == "INTEGER":
                # 小数を整数の列に入れると int() が切り捨てる。
                # 集計だけがずれて、元ファイルと突き合わせるまで気づけない
                frac = num.notna() & (num != num.round())
                if bool(frac.any()):
                    c["型"] = "REAL"
                    degraded.append(
                        f'{c["列名"]}: 小数として保存（整数の指定だったが小数が {int(frac.sum())} 件あった）')
        out[c["列名"]] = _cast(src, c["型"])
    return pd.DataFrame(out), degraded


# =============================================================================
# 書き込み（このアプリで唯一DBに書く場所）
# =============================================================================

def _importer_qi(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def existing_tables(db_path: Path) -> list[str]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def table_columns(db_path: Path, table: str) -> list[str]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        return [r[1] for r in conn.execute(f"PRAGMA table_info({_importer_qi(table)})")]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def import_dataframe(db_path: Path, table: str, df: pd.DataFrame, columns: list[dict],
                     mode: str = "create", timestamp_col: str | None = None,
                     timestamp_value: str | None = None):
    """DataFrame を1テーブルとして書き込む。

    mode: create=新規作成 / replace=作り直す / append=既存に追記
    timestamp_col: 指定すると、その名前の列に取り込み日時を入れて一緒に書く。
                   追記を重ねたとき「いつ取り込んだ分か」を後から絞れるようにするため。
    戻り値: (書き込んだ行数, 型をTEXTに落とした列名の一覧)
    """
    if db_path.parent.resolve() != config.DATA_DIR.resolve():
        raise ImportError_("DBファイルは data/ の直下にしか作れません。")
    table = safe_name(table, fallback="", table=True)
    if not table:
        raise ImportError_("テーブル名を入力してください。")
    if len(df) > config.IMPORT_MAX_ROWS:
        raise ImportError_(
            f"行数が多すぎます（{len(df):,}行 / 上限 {config.IMPORT_MAX_ROWS:,}行）。")
    if not columns:
        raise ImportError_("取り込む列がありません。")
    # 型はこの下で CREATE TABLE の文に入る。呼び出し側が確かめ忘れても、ここで必ず止める
    check_column_types(columns)

    data, degraded = prepare_frame(df, columns)

    write_cols = [{"列名": c["列名"], "型": c["型"]} for c in columns]
    if timestamp_col:
        ts_name = safe_name(timestamp_col, fallback="取得日時")
        if ts_name in {c["列名"] for c in write_cols}:
            raise ImportError_(
                f"取得日時の列名 '{ts_name}' が元データの列名とぶつかっています。別の名前にしてください。")
        stamp = timestamp_value or datetime.now().isoformat(timespec="seconds")
        data[ts_name] = stamp
        write_cols.append({"列名": ts_name, "型": "TEXT"})

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 作り直し（replace）は、いまの表を捨てて新しい列で作り直す。列が減ると、その列を
    # 使っていたビューが壊れたままDBに残り、壊れたビューが1つあるだけで SQLite は
    # まったく無関係な表の改名まで断る。取り込みの前に「いま動いているビュー」を
    # 覚えておき、取り込み後にまだ動くかを確かめる（動かなくなるなら取り込みを取り消す）
    watch_views: list[str] = []
    if mode == "replace" and db_path.exists():
        try:
            watch_views = views_using(db_path, table)
        except Exception as e:
            print(f"[import] ビューの確認を省きました（{e}）")
    # timeout: 裏のスケジューラと画面からの手動更新が重なっても、即エラーにせず順番待ちする
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        alive_before = []
        for v in watch_views:
            try:
                conn.execute(f'SELECT * FROM {_importer_qi(v)} LIMIT 0')
                alive_before.append(v)
            except sqlite3.Error:
                pass                      # 取り込みの前から壊れていたビューは対象外
        # DROP → CREATE → INSERT を1つのまとまりにする。
        # Python の sqlite3 は既定では DDL の前に BEGIN を張らない（DMLの前だけ）ので、
        # ここで自分で張らないと DROP がその場で確定し、
        # INSERT が落ちても元のデータが戻らない（表が空のまま残る）。
        conn.execute("BEGIN")
        have = table in existing_tables(db_path) if db_path.exists() else False
        # 同じ名前のビューがあると、CREATE TABLE も DROP TABLE も SQLite の英語の
        # エラーで落ちる（ビューは existing_tables に出てこないので「新しい表」の
        # つもりで進んでしまう）。何をすればよいかが分かる日本語で先に止める
        row = conn.execute("SELECT type FROM sqlite_master WHERE name = ?",
                           (table,)).fetchone()
        if row and row[0] == "view":
            raise ImportError_(
                f"'{table}' は同じ名前のビューが既にあります。"
                "表とビューは名前を分けてください。"
                "そのビューが不要なら、カタログの「ビュー」タブで先に削除してください。")
        if mode == "create" and have:
            raise ImportError_(f"テーブル '{table}' は既にあります。"
                               "「作り直す」か「追記する」を選ぶか、別の名前にしてください。")
        if mode == "replace":
            conn.execute(f"DROP TABLE IF EXISTS {_importer_qi(table)}")
            have = False
        if not have:
            # 型は引用なしで文に入る。入るのは check_column_types を通った3種類の綴りだけ
            cols_sql = ", ".join(f"{_importer_qi(c['列名'])} {c['型']}" for c in write_cols)
            conn.execute(f"CREATE TABLE {_importer_qi(table)} ({cols_sql})")
        else:
            # 追記先に無い列があると INSERT が落ちるので、先に照合して分かる形で止める。
            # 取得日時だけは後から足せるので ALTER で追加する。
            have_cols = set(table_columns(db_path, table))
            missing = [c["列名"] for c in write_cols if c["列名"] not in have_cols]
            if timestamp_col and safe_name(timestamp_col, "取得日時") in missing:
                ts_name = safe_name(timestamp_col, "取得日時")
                conn.execute(f"ALTER TABLE {_importer_qi(table)} ADD COLUMN {_importer_qi(ts_name)} TEXT")
                missing.remove(ts_name)
            if missing:
                raise ImportError_(
                    f"追記先の '{table}' に無い列があります: {', '.join(missing)}。"
                    "列名を合わせるか、「作り直す」を選んでください。")

        placeholders = ", ".join("?" for _ in write_cols)
        cols_list = ", ".join(_importer_qi(c["列名"]) for c in write_cols)
        rows = list(data[[c["列名"] for c in write_cols]]
                    .itertuples(index=False, name=None))   # _cast で素の値に揃え済み
        conn.executemany(
            f"INSERT INTO {_importer_qi(table)} ({cols_list}) VALUES ({placeholders})", rows)
        # 確定の前に、この表を使っているビューがまだ動くかを確かめる。
        # ここで止めれば（rollback で）元のデータも列もそのまま残る
        broke = []
        for v in alive_before:
            try:
                conn.execute(f'SELECT * FROM {_importer_qi(v)} LIMIT 0')
            except sqlite3.Error:
                broke.append(v)
        if broke:
            raise ImportError_(
                f"このまま取り込むと、次のビューが動かなくなります: {'、'.join(broke)}。"
                "新しいデータには、そのビューが使っている列がありません。"
                "取り込みは行いませんでした（元のデータはそのままです）。"
                "先にカタログの「ビュー」タブでビューを直すか削除してから、もう一度お試しください。")
        conn.commit()
        # WAL のときは、書いた分を本体のファイルへ移しておく（作業ファイルが
        # 大きくなり続けるのを防ぎ、.db を手でコピーした控えが直前の取り込みを含むようにする）。
        # PASSIVE は読み手が居れば「できるところまで」で戻る。TRUNCATE にすると
        # 読み手が居るあいだ待ち続け、取り込み1回ごとに最大30秒止まる
        # （残りは SQLite が後で自動的に移す）
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        return len(rows), degraded
    except sqlite3.Error as e:
        conn.rollback()
        raise ImportError_(f"書き込みに失敗しました: {e}") from e
    except BaseException:
        # SQLite以外の失敗（値の変換・中断など）でも、書きかけを残さない
        conn.rollback()
        raise
    finally:
        conn.close()


def prune_runs(db_path: Path, table: str, timestamp_col: str, keep: int) -> int:
    """取得日時の新しい keep 回分だけ残し、それより古い回を削除する。

    「回」は取得日時の値の種類で数える（1回の取り込みで入った行は同じ値を持つ）。
    取得日時が NULL の行 ―― この仕組みを入れる前から入っていた行 ―― は消さない。
    戻り値は削除した行数。
    """
    keep = int(keep)
    if keep < 1 or not timestamp_col:
        return 0
    table, ts = safe_name(table, table=True), safe_name(timestamp_col, "取得日時")
    if ts not in table_columns(db_path, table):
        return 0
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        cur = conn.execute(
            f"DELETE FROM {_importer_qi(table)} "
            f"WHERE {_importer_qi(ts)} IS NOT NULL AND {_importer_qi(ts)} NOT IN "
            f"(SELECT {_importer_qi(ts)} FROM {_importer_qi(table)} WHERE {_importer_qi(ts)} IS NOT NULL "
            f" GROUP BY {_importer_qi(ts)} ORDER BY {_importer_qi(ts)} DESC LIMIT ?)", (keep,))
        removed = cur.rowcount or 0
        conn.commit()
        return removed
    except sqlite3.Error as e:
        conn.rollback()
        raise ImportError_(f"古い取り込み分の削除に失敗しました: {e}") from e
    finally:
        conn.close()


def table_info(db_path: Path, table: str, timestamp_col: str | None = None) -> dict:
    """1テーブルの中身の要約。「DBの管理」画面で状態を確かめるために使う。

    取得日時の列は、ジョブに設定があればそれを、無ければ既定の列名を探す
    （画面から手で取り込んだテーブルにも付いているため）。
    """
    cols = table_columns(db_path, table)
    ts = None
    for cand in (timestamp_col, config.IMPORT_TIMESTAMP_COLUMN):
        if cand and safe_name(cand, "") in cols:
            ts = safe_name(cand, "")
            break

    info = {"name": table, "columns": cols, "column_count": len(cols),
            "rows": 0, "timestamp_column": ts, "runs": None,
            "latest": None, "oldest": None}
    if not db_path.exists():
        return info
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        info["rows"] = conn.execute(f"SELECT COUNT(*) FROM {_importer_qi(table)}").fetchone()[0]
        if ts:
            row = conn.execute(
                f"SELECT COUNT(DISTINCT {_importer_qi(ts)}), MIN({_importer_qi(ts)}), MAX({_importer_qi(ts)}) "
                f"FROM {_importer_qi(table)} WHERE {_importer_qi(ts)} IS NOT NULL").fetchone()
            info["runs"], info["oldest"], info["latest"] = row[0], row[1], row[2]
    except sqlite3.Error as e:
        info["error"] = str(e)
    finally:
        conn.close()
    return info


def sample_rows(db_path: Path, table: str, limit: int | None = None,
                timestamp_col: str | None = None) -> dict:
    """テーブルの中身を数行だけ覗く（読み取り専用）。

    取得日時の列があれば新しい順に取る。「さっきの取り込みがちゃんと入ったか」を
    確かめるのが主な用途なので、先頭から取ると古い行しか見えず役に立たない。
    """
    table = safe_name(table, table=True)
    limit = int(limit or config.IMPORT_SAMPLE_ROWS)
    cols = table_columns(db_path, table)
    out = {"table": table, "columns": cols, "rows": [], "order_by": None, "limit": limit}
    if not db_path.exists() or not cols:
        out["error"] = "テーブルが見つかりません。"
        return out

    ts = None
    for cand in (timestamp_col, config.IMPORT_TIMESTAMP_COLUMN):
        if cand and safe_name(cand, "") in cols:
            ts = safe_name(cand, "")
            break
    order = f" ORDER BY {_importer_qi(ts)} DESC" if ts else ""
    out["order_by"] = ts

    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        cur = conn.execute(f"SELECT * FROM {_importer_qi(table)}{order} LIMIT ?", (limit,))
        out["columns"] = [d[0] for d in cur.description]
        # BLOB はそのままだとJSONに載らないので、見える形に潰しておく
        out["rows"] = [[v.hex()[:32] if isinstance(v, (bytes, bytearray)) else v
                        for v in row] for row in cur.fetchall()]
    except sqlite3.Error as e:
        out["error"] = str(e)
    finally:
        conn.close()
    return out


def run_count(db_path: Path, table: str, timestamp_col: str) -> int:
    """いま何回分の取り込みが入っているか。"""
    ts = safe_name(timestamp_col or "", "")
    if not ts or ts not in table_columns(db_path, safe_name(table, table=True)):
        return 0
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        row = conn.execute(
            f"SELECT COUNT(DISTINCT {_importer_qi(ts)}) FROM "
            f"{_importer_qi(safe_name(table, table=True))} "
            f"WHERE {_importer_qi(ts)} IS NOT NULL").fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


def drop_table(db_path: Path, table: str) -> str:
    if db_path.parent.resolve() != config.DATA_DIR.resolve():
        raise ImportError_("data/ の外は操作できません。")
    # 他の書き込みと重なったときの待ち時間は、取り込みと同じ 30 秒にする
    # （既定の 5 秒だと、少し混んだだけで「database is locked」で落ちる）
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        # ビューと表で必要な文が違う。両方撃つのは誤り: SQLite は種類が違うと
        # IF EXISTS でも例外にする（実テーブルに DROP VIEW IF EXISTS を撃つと
        # 「use DROP TABLE to delete table X」で落ちる）。先に種類を見る。
        # 綴りの大小は SQLite の DROP 側が吸収するので、探すときも合わせる
        # （BINARY で引くと「見つからない→黙って何もしない」になり、
        #   呼び出し元は掃除だけ進めて、表は残るのに知識だけ消える）
        row = conn.execute(
            "SELECT name, type FROM sqlite_master WHERE name = ? COLLATE NOCASE",
            (table,)).fetchone()
        if row is None:
            raise ImportError_(f"'{table}' はこのDBにありません。")
        real, kind = row[0], row[1]
        conn.execute(f"DROP {'VIEW' if kind == 'view' else 'TABLE'} "
                     f"IF EXISTS {_importer_qi(real)}")
        conn.commit()
        return real                      # 掃除には実物の綴りを渡す
    finally:
        conn.close()


def create_view(db_path: Path, name: str, sql: str, replace: bool = False) -> None:
    """ビュー（実体を持たない、名前を付けたSELECT）を作る。

    SQLは SELECT専用ガードを通ったものだけを渡すこと（呼び出し側で検査する）。
    replace=True なら同名のビューを作り直す（表は作り直さない＝取り違え防止）。
    """
    if db_path.parent.resolve() != config.DATA_DIR.resolve():
        raise ImportError_("data/ の外は操作できません。")
    conn = sqlite3.connect(db_path, timeout=30)      # 待ち時間は取り込みと同じ
    try:
        row = conn.execute(
            "SELECT type FROM sqlite_master WHERE name = ?", (name,)).fetchone()
        if row and row[0] != "view":
            raise ImportError_(f"'{name}' は既にテーブルとして存在します。別の名前にしてください。")
        if row and not replace:
            raise ImportError_(f"ビュー '{name}' は既にあります。別の名前にしてください。")
        if row:
            conn.execute(f"DROP VIEW IF EXISTS {_importer_qi(name)}")
        conn.execute(f"CREATE VIEW {_importer_qi(name)} AS {sql}")
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        raise ImportError_(f"ビューを作れませんでした: {e}")
    finally:
        conn.close()


def list_views(db_path: Path) -> list:
    """DBにあるビューの名前と定義SQL。"""
    if not Path(db_path).exists():
        return []
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    try:
        return [{"name": n, "sql": q} for n, q in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='view' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    finally:
        conn.close()


def view_body(db_path: Path, name: str) -> str:
    """保存されている「CREATE VIEW ... AS」の後ろ（＝SELECT本体）を取り出す。"""
    for v in list_views(db_path):
        if v["name"] == name:
            m = re.search(r"\bAS\b\s*(.+)$", v["sql"] or "", re.S | re.I)
            return (m.group(1) if m else "").strip()
    return ""


# ==========================================================================
# ===== 元 jobs.py
# 定期取り込み（ジョブ）の定義と実行。
#
# 1ジョブ = 「どのファイルを / どう読んで / どのテーブルへ / どの方式で / どの間隔で」。
# 定義は data/import_jobs.yaml に置く（DBファイル自体が全ユーザー共通なのでジョブも共通）。
#
# 実行の入口は4つ。中身はすべて run_job() に集約してある。
#   - 画面の「▶ 今すぐ更新」
#   - ジョブを登録した直後の初回取り込み（全件入れ替えのときだけ）
#   - アプリ内スケジューラ（config.IMPORT_SCHEDULER・既定60秒ごと） ← 本番はこれ
#   - cron から python core.py refresh（スケジューラを切って運用する場合）
# ==========================================================================
import threading
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import yaml

import config
import history
import importer

# 定義ファイルの書き換えとジョブ実行を直列化する。
# 裏で回るスケジューラと、画面からの「▶ 今すぐ更新」が同時に走りうるため。
_jobs_lock = threading.RLock()

#: プロセスをまたぐ直列化の鍵（ファイル）。_jobs_lock はこのプロセスの中だけなので、
#: cron の `python core.py refresh` とアプリ内のスケジューラが同時に走ると、
#: 同じ取り込みが二重に走る（追記なら同じ行が2回入る）。
#: 置き場は DATA_DIR/.job_locks。取れなければ、その回は見送る。
#: 前のプロセスが落ちて残った鍵は、この時間を過ぎたら取り直してよいものとみなす。
JOB_LOCK_STALE_SEC = 3600


def _job_lock_path(job: dict) -> Path:
    import re as _re
    import time as _time                  # この節では未 import（節ごとに import する作り）
    _ = _time
    key = f"{job.get('db_file') or ''}__{job.get('table') or ''}__{job.get('id') or ''}"
    safe = _re.sub(r"[^0-9A-Za-z_.-]", "_", key)[:120]
    return config.DATA_DIR / ".job_locks" / f"{safe}.lock"


def _take_job_lock(job: dict):
    """この取り込みの鍵を取る（取れたらパス、取れなければ None）。"""
    import time
    p = _job_lock_path(job)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            age = time.time() - p.stat().st_mtime
        except OSError:
            return None
        if age < JOB_LOCK_STALE_SEC:
            return None                    # 別のプロセスが実行中
        # 古すぎる鍵。前のプロセスが落ちて残ったものとして取り直す
        print(f"[jobs] 古い鍵を取り直します（{int(age)}秒前）: {p.name}")
        try:
            p.unlink()
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return None
    try:
        os.write(fd, f"{os.getpid()} {datetime.now().isoformat(timespec='seconds')}".encode())
    finally:
        os.close(fd)
    return p


def _free_job_lock(p) -> None:
    if not p:
        return
    try:
        Path(p).unlink()
    except OSError as e:
        print(f"[jobs] 鍵を外せませんでした（次は古い鍵として扱われます）: {e}")

# 画面に出す更新間隔。値は分。0 は「手動のみ」。
INTERVALS = {
    "手動のみ": 0,
    "15分ごと": 15,
    "1時間ごと": 60,
    "3時間ごと": 180,
    "6時間ごと": 360,
    "1日ごと": 1440,
    "1週間ごと": 10080,
}
MODES = {
    "replace": "全件入れ替え（毎回すべて削除して入れ直す）",
    "append": "追記（前回までのデータを残して足す）",
}

# 追記のとき「何回分の取り込みを残すか」。これを超えた古い回は消す。
# 上限を決めておかないと、日次で回すだけでもテーブルが際限なく膨らむ。
MAX_KEEP_RUNS = 800
# 保存回数に既定値は置かない。何回分残すかは業務ごとに違うので、必ず自分で決めてもらう
# （validate_job が空を断る）。
# 開始日時の判定に使う許容。送信のタイムラグで「今」が過去扱いになるのを防ぐ。
START_GRACE_MINUTES = 2


def parse_dt(value) -> datetime | None:
    """画面から来る日時文字列（'2026-08-10T09:00' など）を datetime に。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def validate_job(job: dict, check_start: bool = True) -> list[str]:
    """保存前の点検。画面にそのまま出せる日本語で返す。

    check_start=False にすると開始日時が過去でも通す（登録済みジョブの
    間隔変更や停止/再開など、開始日時を触らない更新のため）。
    """
    errors = []
    if not (job.get("db_file") and job.get("table")):
        errors.append("取り込み先のDBとテーブルを指定してください。")
    if not job.get("source"):
        errors.append("取り込み元のファイルを選んでください。")

    raw_start = str(job.get("start_at") or "").strip()
    if raw_start:
        start = parse_dt(raw_start)
        if start is None:
            errors.append("開始日時の形式が正しくありません。")
        elif check_start and start < datetime.now() - timedelta(minutes=START_GRACE_MINUTES):
            errors.append(f"開始日時に過去の時刻は指定できません"
                          f"（指定: {start:%Y-%m-%d %H:%M}）。今より後の日時にしてください。")

    # 取得日時列は更新の仕方によらず必須。全件入れ替えでも「いつ時点のデータか」が
    # 分からないと、取り込み後の分析で断面を説明できない。
    if not str(job.get("timestamp_column") or "").strip():
        errors.append("取得日時の列名が必須です。")

    # リアルタイム更新は「全件入れ替え」だけに許す。追記で毎回読み直すと、
    # 取得日時が質問のたびに増えて保存回数の意味が壊れるため。
    if job.get("realtime") and job.get("mode") == "append":
        errors.append("リアルタイム更新は「全件入れ替え」のときだけ使えます"
                      "（追記では、質問のたびに取得日時が増えて保存回数が崩れるため）。")

    # 追記は「時系列で溜める」ための設定なので、いつ溜めるかが決まっていないと
    # 意味をなさない（手動で押したときだけ1回ぶん増える、という中途半端な状態になる）。
    # 逆に全件入れ替えは「ファイルを鏡写しにする」ものなので、間隔は要らない。
    if job.get("mode") == "append" and int(job.get("interval_minutes") or 0) <= 0:
        errors.append("追記のときは更新間隔（定期実行）が必須です"
                      "（何回分を溜めるかを決める設定なので、いつ溜めるかも必要です）。")

    if job.get("mode") == "append":
        keep = job.get("keep_runs")
        if keep in (None, ""):
            errors.append("追記のときは保存回数が必須です。")
        else:
            try:
                keep = int(keep)
            except (TypeError, ValueError):
                errors.append("保存回数は数値で指定してください。")
            else:
                if not (1 <= keep <= MAX_KEEP_RUNS):
                    errors.append(f"保存回数は 1〜{MAX_KEEP_RUNS} の範囲で指定してください。")

    # スクレイピングの設定は、時間の上限と質問に応じた再取得の間隔を必ず数で持つ。
    # 空のまま通すと、既定値が変わったときに登録済みの設定の挙動まで変わってしまう。
    if is_scraper(job):
        for key, label, lo, hi in (
                ("scrape_timeout_sec", "タイムアウト（秒）",
                 importer.SCRAPER_TIMEOUT_MIN_SEC, importer.SCRAPER_TIMEOUT_MAX_SEC),
                ("scrape_interval_minutes", "最小間隔（分）",
                 0, importer.SCRAPER_INTERVAL_MAX_MIN)):
            try:
                v = int(job.get(key))
            except (TypeError, ValueError):
                errors.append(f"{label}は数値で指定してください。")
                continue
            if not (lo <= v <= hi):
                errors.append(f"{label}は {lo}〜{hi} の範囲で指定してください。")
    return errors


def is_scraper(job: dict) -> bool:
    """取り込み元がファイルではなく、スクレイピングのスクリプトか。"""
    return (job.get("source_kind") or "file") == "scraper"


def scrape_wait_minutes(job: dict) -> int:
    """質問に応じて取得し直すときの最小間隔（分）。"""
    v = job.get("scrape_interval_minutes")
    return int(importer.scrape_defaults()[1] if v in (None, "") else v)


def manual_run_blocked(job: dict) -> str | None:
    """手で走らせてはいけない設定なら、その理由を返す（問題なければ None）。

    定期実行 × 追記 の組み合わせだけは止める。この2つが重なると、
      ・次回予定が「前回実行＋間隔」で決まるので、手で走らせた分だけ後ろにずれる
      ・保存回数を1回ぶん余計に使い、その回だけ間隔の違うデータが混ざる
    となって、せっかく決めた更新頻度が崩れる。
    全件入れ替えや「手動のみ」の設定は、何度走らせても頻度の意味が変わらないので通す。
    """
    if int(job.get("interval_minutes") or 0) <= 0:
        return None
    if (job.get("mode") or "replace") != "append":
        return None
    label = interval_label(job.get("interval_minutes", 0))
    return (f"「{job.get('name') or 'この設定'}」は定期実行（{label}）＋追記です。"
            "手動で動かすと次回の実行時刻がずれ、保存回数も1回ぶん余計に使うため、"
            "手動実行はできません。どうしても今すぐ入れたいときは、"
            "更新の頻度を「手動のみ」に変えてから実行してください。")


def interval_label(minutes: int) -> str:
    for k, v in INTERVALS.items():
        if v == int(minutes or 0):
            return k
    return f"{minutes}分ごと"


# =============================================================================
# 保存と読み出し
# =============================================================================

def _read() -> list[dict]:
    p = config.IMPORT_JOBS_FILE
    if not p.exists():
        return []
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[jobs] 読めませんでした: {p} ({e})")
        return []
    items = data.get("jobs") if isinstance(data, dict) else data
    return [j for j in (items or []) if isinstance(j, dict) and j.get("id")]


def _write(items: list[dict]) -> None:
    p = config.IMPORT_JOBS_FILE
    config.write_text_atomic(p, yaml.safe_dump({"jobs": items}, allow_unicode=True, sort_keys=False))


def list_jobs() -> list[dict]:
    return sorted(_read(), key=lambda j: (j.get("name") or ""))


def get_job(job_id: str) -> dict | None:
    return next((j for j in _read() if j.get("id") == job_id), None)


def _same_target(a: dict, b: dict) -> bool:
    """同じ取り込み元（ファイル＋シート）を同じDBの同じテーブルへ入れる設定か。"""
    def norm_path(p):
        return os.path.normcase(os.path.normpath(str(p or "").strip()))
    return (norm_path(a.get("source")) == norm_path(b.get("source"))
            and (a.get("sheet") or None) == (b.get("sheet") or None)
            and (a.get("db_file") or "") == (b.get("db_file") or "")
            and (a.get("table") or "") == (b.get("table") or ""))


def find_duplicate(job: dict) -> dict | None:
    """同じ取り込み元→同じテーブルの設定がすでにあれば、それを返す（自分自身は除く）。

    同じ設定が2つあると、同じ時刻に2回追記されて全行が二重になる
    （「保持N回」は取得日時で数えるので、同時刻の2バッチを1回分とみなして両方残す）。
    登録時に止めるためのもの。
    """
    for j in _read():
        if j.get("id") != job.get("id") and _same_target(j, job):
            return j
    return None


def find_target_clash(job: dict) -> dict | None:
    """同じテーブルを狙う「別の取り込み元」の設定があれば返す（自分自身は除く）。

    find_duplicate は同一ファイル→同一テーブルしか見ないので、
    別のファイルから同じテーブルへの2本目が黙って登録できてしまっていた。
    それを許すと、どちらかのファイルが更新されるたびに表の中身が
    入れ替わる綱引きになり、利用者からは「数字が勝手に変わる」ようにしか
    見えない。1テーブルにつき取り込み設定は1本に限る。
    """
    for j in _read():
        if (j.get("id") != job.get("id")
                and (j.get("db_file") or "") == (job.get("db_file") or "")
                and (j.get("table") or "") == (job.get("table") or "")):
            return j
    return None


def save_job(job: dict) -> dict:
    with _jobs_lock:
        job = dict(job)
        # setdefault では駄目。呼び出し側が id=None を明示的に入れてくることがあり、
        # そのまま保存すると読み出し時に落とされて「保存したのに消える」ことになる。
        if not job.get("id"):
            job["id"] = uuid.uuid4().hex[:12]
        if not job.get("created_at"):
            job["created_at"] = datetime.now().isoformat(timespec="seconds")
        items = [j for j in _read() if j.get("id") != job["id"]]
        items.append(job)
        _write(items)
        return job


def delete_job(job_id: str) -> bool:
    with _jobs_lock:
        items = _read()
        left = [j for j in items if j.get("id") != job_id]
        if len(left) == len(items):
            return False
        _write(left)
        return True


# =============================================================================
# 実行タイミング
# =============================================================================

def next_run_at(job: dict) -> datetime | None:
    """次に動く予定の時刻。手動のみなら None。

    開始日時が設定されていれば、それより前には動かさない。
    """
    minutes = int(job.get("interval_minutes") or 0)
    if minutes <= 0:
        return None
    start = parse_dt(job.get("start_at"))
    last = parse_dt(job.get("last_run"))
    if last is None:
        # 一度も動いていない。開始日時があればその時刻、無ければすぐ対象。
        return start or datetime.now()
    nxt = last + timedelta(minutes=minutes)
    return max(nxt, start) if start else nxt


def is_due(job: dict, now: datetime | None = None) -> bool:
    if not job.get("enabled", True):
        return False
    nxt = next_run_at(job)
    return nxt is not None and nxt <= (now or datetime.now())


def due_jobs(now: datetime | None = None) -> list[dict]:
    return [j for j in list_jobs() if is_due(j, now)]


# =============================================================================
# 「設定どおりに更新できていない」ジョブ
#
# 失敗は履歴を見に行かないと分からず、日次の取り込みが月曜から失敗して金曜まで
# 誰も気づかない、が起こり得る。そこで「いま健全でないジョブ」を1か所で判定し、
#   ・チャットのサイドバー（DB名・テーブル名に警告マーク）
#   ・AIの回答（そのテーブルを使う質問に、データが古い可能性を添える）
#   ・管理者へのメール通知
# の3つが同じ判断を使う。
# =============================================================================

def problems() -> list[dict]:
    """設定どおりに更新できていない定期取り込み。

    3種類ある:
      failed   … 前回の実行が失敗した（ファイルが無い・シート名や列が変わった等）
      degraded … 取り込めたが、数値列に文字が混ざって文字として保存した
                 （合計・平均がずれる。元ファイルの値を直すべき）
      overdue  … 有効な自動実行なのに、予定の2周期ぶん以上動いていない
                 （スケジューラが止まっている・アプリが落ちていた等）
    戻り値: [{id, name, db_file, table, kind, since, message}, ...]
    """
    now = datetime.now()
    out = []
    for j in list_jobs():
        if not j.get("enabled", True):
            continue
        if j.get("last_status") == "error":
            out.append({"id": j.get("id"), "name": j.get("name"),
                        "db_file": j.get("db_file"), "table": j.get("table"),
                        "kind": "failed", "since": j.get("last_run") or "",
                        "message": j.get("last_message") or "前回の実行が失敗しました。"})
            continue
        if j.get("last_degraded"):
            cols = "、".join(str(c) for c in j["last_degraded"])
            out.append({"id": j.get("id"), "name": j.get("name"),
                        "db_file": j.get("db_file"), "table": j.get("table"),
                        "kind": "degraded", "since": j.get("last_run") or "",
                        "message": (f"前回の取り込みで、数値の列（{cols}）に数値でない値が混ざり、"
                                    "文字として保存しました。合計や平均がずれる可能性があります。"
                                    "元ファイルの値を確認してください。")})
            continue
        minutes = int(j.get("interval_minutes") or 0)
        last = parse_dt(j.get("last_run"))
        if minutes > 0 and last and (now - last) > timedelta(minutes=minutes * 2):
            out.append({"id": j.get("id"), "name": j.get("name"),
                        "db_file": j.get("db_file"), "table": j.get("table"),
                        "kind": "overdue", "since": j.get("last_run") or "",
                        "message": (f"{interval_label(minutes)}の予定ですが、"
                                    f"{last:%m/%d %H:%M} から更新されていません。"
                                    "自動実行が止まっている可能性があります。")})
    return out


def problems_by_table() -> dict:
    """{(db_file, table): [problem, ...]}。画面やAIの注記で引きやすい形。"""
    out: dict = {}
    for p in problems():
        out.setdefault((p["db_file"], p["table"]), []).append(p)
    return out


# =============================================================================
# 実行
# =============================================================================

def source_path(job: dict) -> Path:
    return Path(job.get("source", ""))


def _source_stamp(job: dict) -> str:
    """元ファイルの版。更新時刻とサイズを見る（中身を読まずに変化を判定する）。

    スクレイピングには「元ファイル」が無いので空。変わったかどうかは
    取りに行くまで分からず、代わりに最小間隔（scrape_wait_minutes）で決める。
    """
    if is_scraper(job):
        return ""
    try:
        st = source_path(job).stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return ""


def source_label(job: dict) -> str:
    """履歴や画面に出す取り込み元の名前。"""
    if is_scraper(job):
        return f"スクレイピング: {job.get('source', '')}"
    return str(job.get("source", ""))


#: いまスクレイピングを実行中のジョブ。同じ設定を同時に2回走らせない
#: （質問が重なるたびに相手サイトへ2回取りに行くのを防ぐ）。
_scraping: set = set()
_scraping_lock = threading.Lock()


def _scraped_frame(job: dict, fetched: dict):
    """スクレイパーの出力から、設定したファイルを DataFrame にする。戻りは (df, ファイル名)。"""
    files = fetched.get("files") or []
    want = str(job.get("scrape_file") or "")
    hit = next((f for f in files if f["name"] == want), None)
    if hit is None:
        if len(files) == 1:
            # ファイル名に日付が付くなど毎回変わる場合。1つしか出来ていなければそれを使う
            hit = files[0]
        else:
            names = "、".join(f["name"] for f in files) or "（なし）"
            raise importer.ImportError_(
                f"設定したファイル「{want}」が出来ていません（出来たもの: {names}）。"
                "スクリプトの出力が変わった可能性があります。"
                "取り込み画面で試し直して設定を作り直してください。")
    df = importer.read_upload(
        hit["data"], hit["name"],
        sheet=job.get("sheet") or None,
        header_row=int(job.get("header_row") or 0),
        delimiter=job.get("delimiter") or None,
        trusted=True)
    return df, hit["name"]


def _after_import(job: dict, res: dict, later: list | None = None) -> None:
    """取り込みが成功したら、表の一覧の控えをその場で差分更新する（取り込みの鍵の外で呼ぶ）。

    手動の取り込みと同じ扱い（触った表だけ値の分布を数え直す。本番で0.4秒＋その表の分）。
    ここで直さないと、次に画面を開いた人の処理の中で全部の作り直し（本番で45秒）が
    始まり、その間は控えが要る全員が待つことになる。
    取り込みの鍵（_jobs_lock）の中で呼ぶと、控えの鍵待ちのぶん定期実行とリアルタイム
    更新まで止まるので、鍵を離してから呼ぶ。失敗しても取り込みの結果は変えない。

    later（リスト）を渡すと、その場では更新しない。表に「数え直し待ち」の印を付けて later に
    積むだけにし、呼び出し側が最後に refresh_profiles(later) でまとめて1回更新する
    （質問のときの取り込み直し。控えの更新は全部の表を読み直すので、取り込んだ表の数だけ
    繰り返すと、朝のように多くの表が書き換わっているとき、それだけで長く待たせる）。
    """
    if not res.get("ok"):
        return
    db_path = config.DATA_DIR / job["db_file"]
    # 表名は import_dataframe が実際に書いた綴り（safe_name 後）に合わせる
    table = importer.safe_name(str(job.get("table") or ""), table=True)
    if later is not None:
        try:
            catalog.mark_recount(db_path, table)
            later.append((db_path, ""))        # 印を付けた。最後の更新は印を見て数え直す
        except Exception as e:
            print(f"[jobs] 数え直し待ちの印を付けられませんでした（最後に名指しで数え直します）: {e}")
            later.append((db_path, table))
        return
    try:
        catalog.refresh_profile(db_path, table)
    except Exception as e:
        print(f"[jobs] 表の一覧の更新に失敗しました（次に開いたときに直します）: {e}")


def refresh_profiles(later: list) -> None:
    """_after_import が later に積んだ分の、表の一覧の控えをまとめて1回更新する。

    数え直す表は「数え直し待ち」の印で決まる（印を付けられなかった表だけ名指しする）。
    待っている間に別の人の処理が数え直しを済ませていれば、控えを読むだけで終わる。
    """
    by_db: dict = {}
    for db_path, table in later:
        by_db.setdefault(db_path, set()).update({table} if table else ())
    del later[:]
    for db_path, tables in by_db.items():
        try:
            if tables:
                catalog.refresh_profile(db_path, tables)
            else:
                catalog.profile_db(db_path)
        except Exception as e:
            print(f"[jobs] 表の一覧の更新に失敗しました（次に開いたときに直します）: {e}")


def run_job(job: dict, kind: str = "auto", user: str | None = None,
            fetched: dict | None = None, later: list | None = None,
            preread: dict | None = None) -> dict:
    """1ジョブを実行して、結果を定義ファイルに書き戻す。

    kind は履歴に残す実行のきっかけ。"auto"=スケジューラ、"job"=画面の「▶ 今すぐ更新」。
    fetched はスクレイピングの出力（importer.run_scraper の戻り）。渡されなければ
    ここで実行する。登録直後の初回は、画面で試した結果をそのまま渡して
    相手サイトへ2回取りに行かないようにする。
    later と preread は、質問のときの取り込み直し（iter_refresh_realtime）だけが渡す。
    later は控えの更新をあとでまとめるためのリスト（_after_import）、preread は
    先に別のプロセスで読んでおいた中身（_preread_frame）。

    例外は投げず、結果を dict で返す（1本こけても他を止めないため）。
      {"ok": bool, "rows": int, "message": str, "degraded": [...]}
    同じスクレイピングが実行中のときは走らせず {"ok": False, "skipped": True} を返す
    （設定ファイルにも履歴にも残さない）。
    """
    if not is_scraper(job) or fetched is not None:
        with _jobs_lock:                   # 同じテーブルへ同時に書かないように直列化する
            # プロセスをまたぐ鍵も取る（cron と アプリ内スケジューラの二重実行を防ぐ）
            lk = _take_job_lock(job)
            if lk is None:
                return {"ok": False, "rows": 0, "degraded": [], "skipped": True,
                        "message": "この取り込みは別のプロセス（cron など）で実行中です。"
                                   "終わるまで前回取り込んだ内容で答えます。"}
            try:
                res = _run_job_locked(job, kind, user, fetched, preread=preread)
            finally:
                _free_job_lock(lk)
        _after_import(job, res, later)     # 鍵の外で（控えの更新で鍵を長く握らない）
        return res

    # スクレイピングはロックの外で走らせる。ロックを握ったまま数分待つと、
    # その間の質問（リアルタイム更新の確認）と定期実行が全部止まるため。
    jid = job.get("id") or job.get("name") or ""
    with _scraping_lock:
        if jid in _scraping:
            return {"ok": False, "rows": 0, "degraded": [], "skipped": True,
                    "message": "このスクレイピングはいま実行中です（別の質問か定期実行）。"
                               "終わるまで前回取り込んだ内容で答えます。"}
        _scraping.add(jid)
    try:
        started = datetime.now()
        try:
            fetched = importer.run_scraper(job.get("source", ""), job.get("scrape_timeout_sec"))
        except importer.ImportError_ as e:
            fetched = {"error": str(e)}
        except Exception as e:                # 想定外でもジョブ一覧は壊さない
            fetched = {"error": f"想定外のエラー: {e}"}
        with _jobs_lock:
            res = _run_job_locked(job, kind, user, fetched, started)
        _after_import(job, res, later)
        return res
    finally:
        with _scraping_lock:
            _scraping.discard(jid)


def _preread_frame(preread: dict | None, stamp: str):
    """先に別のプロセスで読んでおいた中身。使えなければ None（呼び出し側がその場で読む）。

    使うのは「いま見た版と同じ版を、最後まで読めた」ときだけ。先に読んだあとでファイルが
    変わっていた・読めなかった・読む用のプロセスが落ちた、はどれもその場で読み直す。
    読めないときの文面と記録を、その場で読んだときと同じにするため（読む用のプロセスは
    速くするためだけのもので、結果を変えない）。
    """
    if not preread or not stamp or preread.get("stamp") != stamp:
        return None
    try:
        kind, value = preread["read"].result()
    except Exception:
        return None
    if kind != "ok":
        return None
    preread["used"] = True
    return value


def _run_job_locked(job: dict, kind: str = "auto", user: str | None = None,
                    fetched: dict | None = None, started=None,
                    preread: dict | None = None) -> dict:
    started = started or datetime.now()
    result = {"ok": False, "rows": 0, "message": "", "degraded": []}
    removed = 0
    kept = None
    if job.get("id") and get_job(job["id"]) is None:
        # スクレイピングの待ち時間のあいだに設定が削除された。ここで書くと、
        # 消したはずの設定と表が戻ってくる。何も残さずに引き返す
        return {**result, "skipped": True,
                "message": "実行中に設定が削除されたため、取り込みませんでした。"}
    # 元ファイルの版（更新時刻とサイズ）は「読む前」に取る。読んでいる最中に差し替わったとき、
    # 読んだ後の版を記録すると新しい版が「取り込み済み」扱いになり、二度と取り込まれない
    stamp = "" if is_scraper(job) else _source_stamp(job)
    if kind == "realtime" and not is_scraper(job):
        # 鍵を待っている間に、別の質問（や並列に動くロボット）が同じ版を取り込み終えている・
        # 同じ版で失敗していることがある。版をもう一度見比べ、どちらかなら取り込まない。
        # 大きなファイルを、同時に来た質問の数だけ続けて読み直さないため。履歴にも残さない
        fresh = get_job(job.get("id", ""))
        if fresh is not None and stamp:
            if stamp == str(fresh.get("source_stamp") or ""):
                return {**result, "skipped": True,
                        "message": "別の質問が同じ版を取り込み済みのため、取り込み直しませんでした。"}
            if _failed_recently(fresh, stamp):
                return {**result, "skipped": True,
                        "message": "この版は別の質問が試して失敗済みのため、読み直しませんでした。"}
    try:
        if is_scraper(job):
            if fetched is None or fetched.get("error"):
                raise importer.ImportError_((fetched or {}).get("error")
                                            or "スクレイピングの結果がありません。")
            df, src_name = _scraped_frame(job, fetched)
        else:
            path = source_path(job)
            src_name = path.name
            if not importer.is_allowed(path):
                raise importer.ImportError_(
                    "取り込み元のファイルが見つかりません（移動・削除、または許可フォルダの設定変更）。")
            df = _preread_frame(preread, stamp)    # 先に読んであれば（同じ版なら）それを使う
            if df is None:
                df = importer.read_table(
                    path,
                    sheet=job.get("sheet") or None,
                    header_row=int(job.get("header_row") or 0),
                    delimiter=job.get("delimiter") or None,
                )
        cols = [dict(c) for c in (job.get("columns") or [])]
        if not cols:
            cols = importer.plan_columns(df)
        # 登録済みの設定に知らない型が入っていたら動かさない（表は前の内容のまま残す）
        importer.check_column_types(cols, saved=True)
        missing = [c["元の列名"] for c in cols if c["元の列名"] not in df.columns]
        if missing:
            if len(missing) == len(cols):
                # 1列も合わない＝列名の変更ではなく、区切り文字か見出し行の位置が変わった
                found = "、".join(str(c) for c in list(df.columns)[:5])
                raise importer.ImportError_(
                    f"設定した列が1つも見つかりません（ファイル側の見出し: {found}"
                    f"{' …' if len(df.columns) > 5 else ''}）。"
                    "区切り文字・見出し行の位置・シートが変わった可能性があります。"
                    "取り込み画面で開き直して設定を作り直してください。")
            raise importer.ImportError_(
                f"ファイル側に無い列があります: {', '.join(missing)}。"
                "列構成が変わった可能性があります。設定を作り直してください。")

        db_path = config.DATA_DIR / job["db_file"]
        mode = job.get("mode") or "replace"
        ts_col = job.get("timestamp_column") or config.IMPORT_TIMESTAMP_COLUMN
        if len(df) == 0:
            # 見出しだけのファイル（上流の出力が失敗した等）で全件入れ替えすると、
            # テーブルが空になり「成功」で終わる。前回の内容を残して止める。
            # 本当に0件にしたいときは、取り込み画面から手で入れ替える。
            raise importer.ImportError_(
                f"{src_name} にデータ行がありません（見出しだけ）。"
                f"{'テーブルを空にしないため、前回の内容を残しました。' if mode != 'append' else '追記する行が無いため何もしていません。'}"
                "本当に0件なら、取り込み画面から手で入れ替えてください。")
        n, degraded = importer.import_dataframe(
            db_path, job["table"], df, cols, mode=mode,
            timestamp_col=ts_col,
            timestamp_value=started.isoformat(timespec="seconds"),
        )
        message = f"{n:,}行を{'追記' if mode == 'append' else '全件入れ替え'}しました。"
        if degraded:
            # 指定した型のままでは値が変わってしまう列。取り込み自体は通るが
            # 集計がずれるので、黙って通さない
            message += (f" ⚠ 型を変えて保存した列: {', '.join(degraded)}"
                        "（元ファイルの値を確認してください）")

        # 追記のときは、保存回数を超えた古い取り込み分を落とす
        if mode == "append" and ts_col and job.get("keep_runs"):
            removed = importer.prune_runs(db_path, job["table"], ts_col, job["keep_runs"])
            kept = importer.run_count(db_path, job["table"], ts_col)
            result["removed"], result["kept"] = removed, kept
            message += f" 保持 {kept}/{job['keep_runs']}回"
            if removed:
                message += f"（古い {removed:,}行を削除）"
        result.update(ok=True, rows=n, degraded=degraded, message=message)
    except importer.ImportError_ as e:
        result["message"] = str(e)
    except Exception as e:                        # 想定外でもジョブ一覧は壊さない
        result["message"] = f"想定外のエラー: {e}"

    saved = get_job(job.get("id", "")) or dict(job)
    saved.update({
        "last_run": started.isoformat(timespec="seconds"),
        "last_status": "ok" if result["ok"] else "error",
        "last_message": result["message"],
        "last_rows": result["rows"],
        "last_degraded": list(result.get("degraded") or []),
    })
    if result["ok"]:
        # 取り込んだ元ファイルの版（読む前に取ったもの）。リアルタイム更新が
        # 「変わったときだけ動く」ための基準になる（経路によらず記録する）
        saved["source_stamp"] = stamp
        saved.pop("failed_stamp", None)
        saved.pop("failed_at", None)
    elif kind == "realtime" and stamp:
        # 失敗した版を覚え、しばらくは質問のたびに読み直さない（_failed_recently）。
        # 鍵の中で書くので、並んで待っていた質問にも見える
        saved["failed_stamp"] = stamp
        saved["failed_at"] = started.isoformat(timespec="seconds")
    save_job(saved)
    history.add_import_record(job.get("db_file", ""), job.get("table", ""),
                result["ok"], result["message"], kind=kind,
                mode=job.get("mode") or "replace", rows=result["rows"],
                removed=removed, kept=kept, keep=job.get("keep_runs"),
                source=source_label(job), sheet=job.get("sheet"),
                job_id=job.get("id"), job_name=job.get("name"),
                user=user, started=started)
    return result


# =============================================================================
# リアルタイム更新
#
# 「取り込み → SQLite → 質問」の形だと、元ファイルを直したことが次の定期実行まで
# 反映されない。リアルタイムを付けたジョブは、質問を受けた時点で元ファイルの
# 更新時刻を見て、前回の取り込みより新しければその場で取り込み直す。
#
#   ・変わっていなければ何もしない（普段の速さは落ちない）
#   ・読めなければ前回取り込んだ内容のまま答える（途中まで書かれたファイルや、
#     Excel を開いている最中に、壊れた状態で読み込んで上書きしないため）
#   ・全件入れ替えのみ。追記は取得日時の回数管理と衝突するので validate で禁止
# =============================================================================

def realtime_jobs() -> list[dict]:
    """リアルタイム更新が有効なジョブ。停止中のものは含めない。"""
    return [j for j in list_jobs()
            if j.get("realtime") and j.get("enabled", True)
            and (j.get("mode") or "replace") != "append"]


def _note_realtime_failure(job: dict, message: str) -> bool:
    """リアルタイム更新でしか気づけない失敗を、定期実行と同じ形で記録する。

    定期実行のジョブなら、元ファイルが消えても次の実行が失敗して
    last_status="error" になり、problems() の failed として拾われる
    （サイドバーの⚠・AIへの注記・管理者へのメール）。
    ところがリアルタイム専用（更新間隔＝手動のみ）のジョブには、その受け皿が
    無かった。run_job を通らないので last_status は "ok" のまま、
    problems() の overdue も interval が 0 なので対象外。結果、警告がどこにも
    出ないまま、消えたファイルの「前回取り込んだ内容」で答え続けることになる。

    質問のたびに呼ばれるので、状態が変わったときだけ書く
    （毎回書くとジョブ定義と履歴が肥大する）。戻り値は今回新しく記録したか。
    """
    # 読んで直して保存するまでを1本にする。鍵の外でやると、ちょうど動いた
    # 定期実行の記録（取り込んだ版・最後に動いた時刻）と取り合いになって消える
    with _jobs_lock:
        saved = get_job(job.get("id", ""))
        if saved is None:
            return False
        if saved.get("last_status") == "error" and saved.get("last_message") == message:
            return False                   # 既に同じ理由で記録済み。黙って続ける
        saved["last_status"] = "error"
        saved["last_message"] = message
        # last_run は触らない。実行していないので「最後に動いた時刻」は変わらない。
        # source_stamp も残す。ファイルが戻ったとき、版が違えば取り込み直せる。
        save_job(saved)
    history.add_import_record(
        job.get("db_file", ""), job.get("table", ""), False, message,
        kind="realtime", mode=job.get("mode") or "replace", rows=0,
        source=job.get("source", ""), sheet=job.get("sheet"),
        job_id=job.get("id"), job_name=job.get("name"))
    return True


def _failed_recently(job: dict, stamp: str) -> bool:
    """この版は、ついさっき試して失敗したばかりか（それならしばらく読み直さない）。

    「失敗した版は二度と試さない」にすると、共有フォルダの瞬断や、誰かがExcelで
    開いていて読めなかっただけの失敗でも、ファイルを上書きし直すまで永久に
    古い内容のまま答え続けてしまう。config.IMPORT_REALTIME_RETRY_MINUTES ごとに
    1回だけ試し直す。いつ失敗したかの記録が無い古い設定は、すぐ1回試し直す。
    """
    if not stamp or stamp != str(job.get("failed_stamp") or ""):
        return False
    at = parse_dt(job.get("failed_at"))
    if at is None:
        return False
    return (datetime.now() - at) < timedelta(minutes=config.IMPORT_REALTIME_RETRY_MINUTES)


def refresh_realtime(scope: list[dict]) -> list[dict]:
    """スコープ内のテーブルのうち、元ファイルが更新されたものを取り込み直す。

    質問のたびに呼ばれる。戻り値は実際に取り込み直したぶんの記録で、
    呼び出し側が画面やログに出すために使う（何も無ければ空リスト）。
    """
    return [rec for kind, rec in iter_refresh_realtime(scope) if kind == "done"]


#: 先読みの台帳。(設定ID, 版) → (読み込みの受け皿, ファイルの大きさ)。
#: 同じ版を2つの質問が同時に先読みしないため（後から来た質問は同じ読み込みを待つ）と、
#: 先に読んでメモリに置く量を全体で抑えるため（個数は読む用のプロセスの数まで、
#: 大きさの合計は config.IMPORT_READ_AHEAD_MB まで）。載せた質問が、取り込み終えたら外す。
_ahead: dict = {}
_ahead_lock = threading.Lock()


class _ReadAhead:
    """書き換わったファイルを、取り込む順番が来る前に別のプロセスで読んでおく（1回の質問に1つ）。

    取り込みは1表ずつ「読む → 書く」の順で、時間がかかるのは読む部分。書き換わったファイルが
    続いているときは、いまの表を取り込んでいる間に、後ろの表のファイルを読む用のプロセス
    （importer.read_pool）に読ませておく。順番が来たら読み終えた中身を受け取って書くだけになる。

    ・先読みは速くするためだけのもの。使うのは、順番が来たときに版が同じで、最後まで読めた
      ものだけ（_preread_frame）。それ以外はいままでどおりその場で読む
    ・書き換わったファイルが1つだけのときは何も起動しない（後ろに候補が無ければ頼まない）
    ・読む用のプロセスの準備ができていないときも待たない（その場で読む。準備は裏で進む）
    """

    def __init__(self):
        self.jobs: list = []
        self.pos = 0                # 後ろをどこまで見たか（同じ設定のファイルを何度も調べない）
        self.held: dict = {}        # 設定ID → {"stamp": 版, "read": 受け皿}。順番が来たら take で渡す
        self.mine: set = set()      # この質問が台帳に載せた分（取り込み終えたら外す）
        self.used = 0               # 先に読んだ中身を実際に使った数（ログ用）

    @staticmethod
    def _changed(job: dict) -> str:
        """この設定がいま取り込み直しの対象なら、その版（iter_refresh_realtime と同じ見方）。"""
        if is_scraper(job) or not job.get("id"):
            return ""
        stamp = _source_stamp(job)
        if (not stamp or stamp == str(job.get("source_stamp") or "")
                or _failed_recently(job, stamp)):
            return ""
        return stamp

    def _ask(self, pool, job: dict, stamp: str):
        """先読みを頼む。戻り値は 受け皿 / False（この設定は先読みしない）/ None（いまは空きが無い）。"""
        try:
            path = source_path(job)
            size = int(stamp.rsplit(":", 1)[-1] or 0)
            limit = float(config.IMPORT_READ_AHEAD_MB or 0) * 1024 * 1024
            if size > limit:
                return False               # 大きすぎる。メモリに置かず、順番が来てからその場で読む
            importer.check_readable(path)  # 許可の外・大きすぎは、順番が来たときにいつもの文面で断る
            args = {"path": str(path), "sheet": job.get("sheet") or None,
                    "header_row": int(job.get("header_row") or 0),
                    "delimiter": job.get("delimiter") or None}
        except Exception:
            return False
        key = (str(job["id"]), stamp)
        with _ahead_lock:
            hit = _ahead.get(key)
            if hit is not None:
                return hit[0]              # 別の質問が同じ版を読んでいる。同じ読み込みを待つ
            if (len(_ahead) >= pool.size
                    or sum(v[1] for v in _ahead.values()) + size > limit):
                return None
            read = pool.ask(**args)
            if read is None:
                return None                # 準備のできたプロセスが無い（裏で起動が始まる）
            _ahead[key] = (read, size)
            self.mine.add(key)
            return read

    def look(self, i: int) -> None:
        """i 番目を取り込む直前に呼ぶ。後ろの設定を順に見て、書き換わっているファイルを読ませておく。"""
        pool = importer.read_pool()
        if pool is None:
            return
        # 順番が過ぎたのに受け取られなかった分（その間にファイルが消えた等）は手放す
        for jid in [k for k, v in self.held.items() if v["i"] < i]:
            self.held.pop(jid, None)
            self.release({"id": jid})
        self.pos = max(self.pos, i + 1)
        while self.pos < len(self.jobs) and len(self.held) < pool.size:
            job = self.jobs[self.pos]
            stamp = self._changed(job)
            if stamp:
                read = self._ask(pool, job, stamp)
                if read is None:
                    return                 # いまは頼めない。次の表の番でもう一度見る
                if read is not False:
                    self.held[str(job["id"])] = {"stamp": stamp, "read": read, "i": self.pos}
            self.pos += 1

    def take(self, job: dict) -> dict | None:
        """この設定の先読み（無ければ None）。"""
        return self.held.pop(str(job.get("id") or ""), None)

    def release(self, job: dict | None = None, pre: dict | None = None) -> None:
        """取り込み終えた設定の分（job を省くと全部）を台帳から外す。"""
        if pre and pre.get("used"):
            self.used += 1
        jid = None if job is None else str(job.get("id") or "")
        with _ahead_lock:
            for key in [k for k in self.mine if jid is None or k[0] == jid]:
                _ahead.pop(key, None)
                self.mine.discard(key)

    def close(self) -> None:
        self.held.clear()
        self.release()
        if self.used:
            print(f"[realtime] {self.used}個のファイルを、順番が来る前に別のプロセスで読んでおきました。")


def iter_refresh_realtime(scope: list[dict]):
    """refresh_realtime の本体。取り込み直しを始める前に ("start", (ジョブ, 理由)) を、
    終わるごとに ("done", 記録) を yield する。逐次表示が「いま何をしているか」を画面に出すために分けた。

    表の一覧の控えの更新は、取り込んだ表ごとではなく、全部終わってからまとめて1回行う
    （途中で止められても・失敗しても、取り込めた分の更新は必ず行う）。
    """
    if not scope:
        return
    later: list = []                 # 取り込んだ表（控えの更新をまとめるため。_after_import が積む）
    ahead = _ReadAhead()             # 書き換わったファイルの先読み
    try:
        yield from _iter_refresh_realtime(scope, later, ahead)
    finally:
        ahead.close()
        refresh_profiles(later)


def _view_sources(scope: list[dict], candidates: set) -> set:
    """対象に入っているビューが中で読んでいる表のうち、candidates に入っているもの。

    ビューは実体を持たず、読むたびに元の表を読む。ビューだけが対象のとき（ビューだけを読む
    マイロボット・サイドバーで元の表を外してビューを残した質問）に元の表を取り込み直しから
    外すと、元ファイルが書き換わっていても古い内容のまま答えてしまう。
    ビューの中のビューもたどる。名前の見方は SQL の見張り（_view_closure）と同じにする
    ＝ビューを通して読める表と、取り込み直す表が食い違わない。
    """
    out: set = set()
    if not candidates:
        return out
    for s in scope:
        try:
            views = {str(v["name"]): str(v.get("sql") or "")
                     for v in importer.list_views(Path(s["path"]))}
        except (sqlite3.Error, OSError) as e:
            # 定義を読めない（DBが混んでいる等）。名指しの表の取り込み直しまで止めない。
            # ビューの分は前回の内容で答え、次の質問でまた試す
            print(f"[realtime] ビューの元の表を調べられませんでした"
                  f"（ビューの分は前回の内容で答えます）: {e}")
            continue
        todo = [t for t in (s.get("tables") or []) if t in views]
        seen: set = set()
        while todo:
            v = todo.pop()
            if v in seen:
                continue
            seen.add(v)
            body = views[v]
            out |= {c for c in candidates if _names_in(body, c)}
            todo += [n for n in views if n not in seen and _names_in(body, n)]
    return out


def _iter_refresh_realtime(scope: list[dict], later: list, ahead: _ReadAhead):
    wanted = {str(s.get("name") or Path(s["path"]).name) for s in scope}
    # 表まで指定されていれば、その表の設定だけを見る（SQLガードも対象の表しか通さないので
    # 外の表を追随させても読めない。ロボット実行は自分が使う表だけを渡してくる）
    wanted_tables = {t for s in scope for t in (s.get("tables") or [])}
    live = [job for job in realtime_jobs() if job.get("db_file") in wanted]
    if wanted_tables:
        # ただしビューは別。対象のビューが中で読む表は、名指しされていなくても読まれるので
        # 一緒に追随させる。外れた表があるときだけ調べる（全部が対象のいつもの質問では何もしない）
        outside = {str(job.get("table")) for job in live} - wanted_tables
        if outside:
            wanted_tables |= _view_sources(scope, outside)
    todo = [job for job in live
            if not wanted_tables or job.get("table") in wanted_tables]
    ahead.jobs = todo
    for i, job in enumerate(todo):
        if is_scraper(job):
            # 「変わったか」は取りに行くまで分からない。前回の実行（成功・失敗とも）から
            # 最小間隔が経っていれば取り直し、経っていなければ前回の内容で答える。
            # 失敗も last_run に残るので、壊れたサイトへ質問のたびに行き続けることはない
            last = parse_dt(job.get("last_run"))
            if last and (datetime.now() - last) < timedelta(minutes=scrape_wait_minutes(job)):
                continue
            yield ("start", (job, "スクレイピング。最長"
                             f"{int(job.get('scrape_timeout_sec') or importer.scrape_defaults()[0])}秒"))
            res = run_job(job, kind="realtime", later=later)
            if res.get("skipped"):
                continue                   # 別の質問が取得中。終われば次の質問から効く
            yield ("done", {"job": job.get("name") or job.get("table"), "ok": res.get("ok"),
                            "table": job.get("table"), "db_file": job.get("db_file"),
                            "rows": res.get("rows"),
                            "message": res.get("message") or ""})
            continue
        stamp = _source_stamp(job)
        if not stamp:
            # ファイルが見当たらない。前回の内容のまま答える（黙って古いデータにしない
            # ために記録は残す）。ジョブ側にも失敗として残し、定期実行が失敗した
            # ときと同じ経路（サイドバーの⚠・AIへの注記・管理者へのメール）に乗せる。
            msg = ("取り込み元のファイルが見つかりません。"
                   "前回取り込んだ内容で回答します。")
            _note_realtime_failure(job, msg)
            yield ("done", {"job": job.get("name") or job.get("table"), "ok": False,
                            "table": job.get("table"), "db_file": job.get("db_file"),
                            "message": msg})
            continue
        if _failed_recently(job, stamp):
            # この版はついさっき試して駄目だった。質問のたびに読み直しても結果は同じで、
            # 大きなファイルだと1問ごとに数十秒待たせ、履歴も同じ失敗で埋まる。
            # ファイルが変わったら（stamp が違ったら）、または間隔が経ったらまた試す
            continue
        if stamp == str(job.get("source_stamp") or ""):
            # 変わっていない。ただし「ファイルが無い」で失敗扱いになった後、
            # 同じ内容のまま戻ってきた場合はここに来る。中身は前回取り込んだものと
            # 一致しているので取り込み直しは不要だが、警告だけは下ろす
            # （下ろさないと、ファイルが次に変わるまで⚠が出続ける）。
            if job.get("last_status") == "error":
                with _jobs_lock:           # 読む→直す→保存を1本にする（取り合いで消えないように）
                    saved = get_job(job.get("id", ""))
                    if saved is not None:
                        saved["last_status"] = "ok"
                        saved["last_message"] = ("取り込み元のファイルが戻りました"
                                                 "（内容は前回取り込んだものと同じ）。")
                        save_job(saved)
                if saved is not None:
                    yield ("done", {"job": job.get("name") or job.get("table"), "ok": True,
                                    "table": job.get("table"), "db_file": job.get("db_file"),
                                    "message": saved["last_message"]})
            continue                       # 変わっていない
        # 版の記録（取り込んだ版・失敗した版）は run_job 側が鍵の中で行う。
        # 失敗した版は、ファイルが変わるまで再挑戦しない
        ahead.look(i)                  # この表を取り込んでいる間に、後ろの書き換わったファイルを読ませておく
        yield ("start", (job, "ファイルが更新されていました"))
        pre = ahead.take(job)
        try:
            res = run_job(job, kind="realtime", later=later, preread=pre)
        finally:
            ahead.release(job, pre)
        if res.get("skipped"):
            continue                   # 鍵を待つ間に、別の質問が同じ版を取り込み終えていた（または失敗済み）
        yield ("done", {"job": job.get("name") or job.get("table"), "ok": res.get("ok"),
                        "table": job.get("table"), "db_file": job.get("db_file"),
                        "rows": res.get("rows"),
                        "message": res.get("message") or ""})


# ==========================================================================
# ===== 元 scheduler.py
# アプリ内スケジューラ。cron や常駐サービスを別に用意せず、Pythonだけで定期実行する。
#
# アプリ起動時にデーモンスレッドを1本立て、一定間隔で「期限が来たジョブ」を実行する。
# 画面を誰も開いていなくても、アプリのプロセスが生きていれば動く。
#
#   create_app() ──start()──▶ [aiagent-import-scheduler スレッド]
#                                 └─ 60秒ごと: jobs.due_jobs() → jobs.run_job()
#
# このスレッドにはリクエストの文脈が無いので、Flask の g や request は使わない。
# 状態は _state に置いて画面側から読む。
# ==========================================================================
import atexit
import threading
import traceback
from datetime import datetime

import config
import jobs

# 名前でスレッドの生存を確認する。モジュールが再読込されてもフラグに頼らず
# 二重起動を防げる（開発中にファイルを保存するとStreamlitが読み直すため）。
_THREAD_NAME = "aiagent-import-scheduler"

# 終了時に眠っているスレッドを起こして片付けるための合図。
# sleep() で寝かせたままプロセスを終わらせると、後始末中に標準出力を掴んだままになり
# 「_enter_buffered_busy ... daemon threads」で異常終了することがある。
_stop = threading.Event()

_state: dict = {
    "started_at": None,
    "last_tick": None,
    "tick_count": 0,
    "last_ran": [],        # 直近に実行したジョブ [{name, ok, message, at}]
    "last_error": None,
}
#: 「直近の実行」は取り込みの周回とマイロボットの周回（別スレッド）の両方が足す。
#: 読む→足す→書くの間に相手が書くと片方の記録が消えるので、鍵を通す
_state_lock = threading.Lock()


def _note_ran(entries: list) -> None:
    """直近の実行記録に足す（新しい10件だけ残す）。"""
    with _state_lock:
        _state["last_ran"] = (list(_state.get("last_ran") or []) + list(entries))[-10:]


def is_running() -> bool:
    return any(t.name == _THREAD_NAME and t.is_alive() for t in threading.enumerate())


def stopping() -> bool:
    """終了の合図が出ているか（長い周回の途中で切り上げるために見る）。"""
    return _stop.is_set()


def scheduler_status() -> dict:
    return {**_state, "running": is_running(),
            "tick_sec": config.IMPORT_SCHEDULER_TICK_SEC,
            "enabled": config.IMPORT_SCHEDULER}


#: マイロボットの定期実行を回すスレッドの名前（1本だけ立てる目印）
_ROBOT_THREAD_NAME = "aiagent-robot-runner"


def _scheduler_log(msg: str) -> None:
    if _stop.is_set():                 # 終了処理中は標準出力に触らない
        return
    try:
        print(f"[scheduler {datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)
    except (ValueError, OSError):      # 出力先が既に閉じられている
        pass


#: 前回の周回で「設定どおりに更新できていなかった」ジョブ。変化を見るために持つ。
_prev_problems: list = []


def tick() -> list:
    """期限が来たジョブを実行する（スレッドの1周分。テストからも呼べる）。"""
    global _prev_problems
    ran = []
    for job in jobs.due_jobs():
        res = jobs.run_job(job)
        ran.append({"name": job.get("name") or job.get("id"), "ok": res["ok"],
                    "message": res["message"],
                    "at": datetime.now().isoformat(timespec="seconds")})
        _scheduler_log(("OK  " if res["ok"] else "NG  ") + f"{job.get('name')}: {res['message']}")
    # マイロボットの定期実行は別のスレッドで（重いロボットが取り込みの周回や他の人のロボットを遅らせない）。
    # 前の分がまだ動いていれば今回は起こさない（次の周回で拾う）
    if not any(t.name == _ROBOT_THREAD_NAME and t.is_alive() for t in threading.enumerate()):
        threading.Thread(target=_robots_pass, name=_ROBOT_THREAD_NAME, daemon=True).start()
    _state["last_tick"] = datetime.now().isoformat(timespec="seconds")
    _state["tick_count"] += 1
    if ran:
        # 足す形にする。丸ごと置き換えると、別スレッドで動いたマイロボットの記録が消える
        _note_ran(ran)
    # 「健全→失敗」「失敗→復旧」の変わり目だけ管理者に知らせる
    try:
        import mailer
        cur = jobs.problems()
        if _state["tick_count"] > 1:          # 起動直後の1周目は「変化」ではないので送らない
            r = mailer.alert_import_problems(cur, _prev_problems)
            if r:
                _scheduler_log(f"管理者に通知: {r.get('message', '')}")
        _prev_problems = cur
    except Exception as e:
        _scheduler_log(f"通知の判定に失敗（続行）: {e}")
    return ran


def _robots_pass() -> None:
    """時刻が来たマイロボットを1周分動かす（tick から別スレッドで起こされる）。"""
    try:
        for r in run_scheduled_robots():
            entry = {"name": f"🤖 {r['name']}（{r['user']}）", "ok": r["ok"],
                     "message": r["message"], "at": r["at"]}
            _note_ran([entry])
            _scheduler_log(("OK  " if r["ok"] else "NG  ") + f"🤖 {r['name']}（{r['user']}）: {r['message']}")
    except Exception as e:
        _scheduler_log(f"マイロボットの定期実行でエラー（続行）: {e}")


def _loop() -> None:
    _scheduler_log(f"開始（{config.IMPORT_SCHEDULER_TICK_SEC}秒ごとに確認）")
    while not _stop.is_set():
        try:
            tick()
            _state["last_error"] = None
        except Exception as e:
            # 1周こけても止めない。止まると以後ずっと更新されなくなるため。
            _state["last_error"] = f"{e}"
            _scheduler_log("巡回でエラー: " + traceback.format_exc(limit=3).replace("\n", " "))
        # sleep ではなく wait。停止の合図が来たら即座に抜ける。
        _stop.wait(max(5, config.IMPORT_SCHEDULER_TICK_SEC))


def stop(timeout: float = 2.0) -> None:
    """スレッドを止める（プロセス終了時に自動で呼ばれる）。

    マイロボットの周回も少しだけ待つ。実行し終えたのに書き戻す前に落とすと、
    次に起動したときもう一度動いてしまう（ファイルやメールが二重になる）ため。
    """
    _stop.set()
    for t in threading.enumerate():
        if (t.name in (_THREAD_NAME, _ROBOT_THREAD_NAME) and t.is_alive()
                and t is not threading.current_thread()):
            t.join(timeout=timeout)


def start() -> bool:
    """スケジューラを起動する。何度呼んでも1本しか立たない。"""
    if not config.IMPORT_SCHEDULER:
        return False
    if is_running():
        return False
    try:
        n = _robots_reconcile_stuck()
        if n:
            _scheduler_log(f"前回、実行の途中でアプリが止まったマイロボット {n}件を「中断」に直しました。")
    except Exception as e:                 # 直せなくても、スケジューラは動かす
        _scheduler_log(f"「実行中」のまま残った印を直せませんでした（続行）: {e}")
    _stop.clear()
    t = threading.Thread(target=_loop, name=_THREAD_NAME, daemon=True)
    t.start()
    atexit.register(stop)
    _state["started_at"] = datetime.now().isoformat(timespec="seconds")
    return True


# ==========================================================================
# ===== 元 cleanup.py
# テーブル・DBを消したときの後片付け。
#
# 消すこと自体は DROP TABLE とファイル移動で済む。面倒なのはその後で、
# 参照は方々に散らばっている。
#
#   ・そのDBの .meta.yaml  … 説明・関連・用語・例文・検算ルール・ER図の配置
#   ・他のDBの .meta.yaml  … DBをまたぐ関連、ER図に借りたテーブル
#   ・定期取り込みの設定    … 残すと、消したテーブルが次の実行で復活する
#   ・利用者ごとの選択      … 「対象データ」に消えたDBが残り続ける
#
# 放っておくと、AIには存在しないテーブルの説明が渡り続け、例文の検証は
# 「no such table」で落ちる。掃除をここに集めて、消し忘れが出ないようにする。
#
# 消す前の「何が巻き添えになるか」も同じ規則で数える（table_impact）。
# 数えるだけの関数は何も書き換えない。
# ==========================================================================
import re
from pathlib import Path

import catalog
import config
import db
import history          # 削除・改名を更新履歴（import_history.jsonl）にも反映する
import jobs
import prefs
import verify


# =============================================================================
# SQLがそのテーブルを触っているか
# =============================================================================

def uses_table(sql: str, table: str, alias: str | None = None) -> bool:
    """SQL文字列がそのテーブル名を参照しているか。

    "orders" と "demo_sales.orders" の両方を見る。素の名前だけを探すと
    DB名で修飾された書き方（例文はたいていこちら）を取りこぼし、
    修飾ありだけを探すと単一DBの例文を取りこぼす。
    構文解析まではしない。掃除の判定なので、取りこぼすより拾いすぎるほうがまし。
    ただし何を消したかは呼び出し側で必ず報告すること。
    """
    if not table:
        return False
    text = str(sql or "")
    t = r'"?' + re.escape(table) + r'"?(?![\w])'
    if re.search(r'(?<![\w."])' + t, text, re.IGNORECASE):
        return True
    if alias and re.search(r'(?<![\w."])' + re.escape(alias) + r'\s*\.\s*' + t,
                           text, re.IGNORECASE):
        return True
    return False


def _rel_text(rel: dict) -> str:
    return f"{rel.get('from', '')} → {rel.get('to', '')}"


def _ep_hits(rel: dict, own_alias: str, alias: str, table: str | None) -> bool:
    """関連の端点が (alias, table) を指しているか。table=None ならDB丸ごと。"""
    for key in ("from", "to"):
        ep = catalog.parse_endpoint_cols(rel.get(key, ""), own_alias)
        if ep and ep[0] == alias and (table is None or ep[1] == table):
            return True
    return False


# =============================================================================
# メタの掃除（1ファイルぶん）
# =============================================================================

def _scrub_meta(meta: dict, own_alias: str, alias: str, table: str | None) -> dict:
    """meta から (alias, table) への参照を落とす。落としたものを返す。

    meta はその場で書き換える。table=None なら、そのDBへの参照すべて。
    自分自身のDB（own_alias == alias）かどうかで消す範囲が変わる:
      自分   … テーブルの説明・用語・例文・検算も消す
      他所   … 関連とER図の置き場所だけ（例文は他DBのテーブルを引くこともある）
    """
    hit: dict = {"relationships": [], "glossary": [], "examples": [],
                 "checks": [], "tables": [], "er_layout": [], "tools": []}
    mine = own_alias == alias

    rels = meta.get("relationships") or []
    keep = [r for r in rels if not _ep_hits(r, own_alias, alias, table)]
    if len(keep) != len(rels):
        hit["relationships"] = [_rel_text(r) for r in rels
                                if _ep_hits(r, own_alias, alias, table)]
        meta["relationships"] = keep
    if not meta.get("relationships"):
        meta.pop("relationships", None)

    # ER図の配置（"alias.table": [x, y]）
    layout = meta.get("er_layout") or {}
    lgone = [k for k in layout
             if str(k).split(".")[0] == alias
             and (table is None or str(k).split(".")[-1] == table)]
    if lgone:
        hit["er_layout"] = lgone
        for k in lgone:
            layout.pop(k, None)
        if not layout:
            meta.pop("er_layout", None)

    if not mine:
        return hit

    # --- ここから先は自分のDBのときだけ -------------------------------------
    if table is None:
        return hit                      # DBごと消えるのでファイルごと処分される

    tables = meta.get("tables") or {}
    if table in tables:
        hit["tables"] = [table]
        tables.pop(table, None)
        if not tables:
            meta.pop("tables", None)

    # DB全体の用語。SQL式がそのテーブルを引いているものだけ消す。
    # 説明文だけの用語は、文中にテーブル名が出てきても残す（文章なので）
    gl = meta.get("glossary") or {}
    gone_terms = [t for t, v in gl.items()
                  if isinstance(v, dict) and uses_table(v.get("sql"), table, alias)]
    if gone_terms:
        hit["glossary"] = gone_terms
        for t in gone_terms:
            gl.pop(t, None)
        if not gl:
            meta.pop("glossary", None)

    exs = meta.get("examples") or []
    left = [e for e in exs if not uses_table(e.get("sql"), table, alias)]
    if len(left) != len(exs):
        hit["examples"] = [str(e.get("q") or e.get("sql") or "")[:60]
                           for e in exs if uses_table(e.get("sql"), table, alias)]
        meta["examples"] = left
        if not left:
            meta.pop("examples", None)

    # ユーザー定義ツールのSQL。ここを見ていなかったので、
    # 消した表を使うツールがカタログに残り、AIに配られ続けていた
    tls = meta.get("tools") or []
    keep_tools = [x for x in tls
                  if not uses_table(str((x or {}).get("sql") or ""), table, alias)]
    if len(keep_tools) != len(tls):
        hit["tools"] = [str((x or {}).get("name") or "")
                        for x in tls if x not in keep_tools]
        meta["tools"] = keep_tools
        if not keep_tools:
            meta.pop("tools", None)

    cks = verify.normalize(meta.get("checks"))
    def ck_hits(c):
        return any(uses_table(s, table, alias) for s in
                   (c["left"]["sql"], c["right"]["sql"], c.get("drilldown") or ""))
    left = [c for c in cks if not ck_hits(c)]
    if len(left) != len(cks):
        hit["checks"] = [c["name"] for c in cks if ck_hits(c)]
        meta["checks"] = left
        if not left:
            meta.pop("checks", None)

    return hit


def _merge(into: dict, where: str, hit: dict) -> None:
    """掃除の結果を「どのDBで何を消したか」の形で積む。"""
    for key, items in hit.items():
        for it in items:
            into.setdefault(key, []).append({"db": where, "text": it})


# =============================================================================
# 下見（消す前に見せる。何も書き換えない）
# =============================================================================

def _cleanup_walk(alias: str, table: str | None, apply: bool, skip: Path | None = None) -> dict:
    """全DBのメタを見て、(alias, table) への参照を数える／消す。

    apply=False なら保存しない。skip はそのDB自身のファイル（消すので触らない）。

    load_meta が返すのは控え（キャッシュ）そのものなので、必ず写しを取ってから
    書き換える。ここを直に触ると、削除前の「巻き添えの下見」（apply=False）が
    控えを先に消してしまい、本番の掃除が「消すものが無い」と判断して
    ファイルを書き換えない ＝ 消したテーブルの説明が残り続ける。
    """
    import copy

    found: dict = {}
    for f in db.list_db_files():
        if skip is not None and f == skip:
            continue
        own = db.alias_for(f)
        before = catalog.load_meta(f)
        meta = copy.deepcopy(before)
        hit = _scrub_meta(meta, own, alias, table)
        if any(hit.values()):
            _merge(found, own, hit)
            if apply:
                catalog.save_meta(f, meta)
                # 用語集・例文の履歴にも「掃除で消えた」と残す。残さないと、履歴では登録されたままに見える
                # のに本体から消えていて、ロック中の用語や例文も黙って無くなる（点検 2026-11-03）
                _log_scrubbed(f.name, before, meta, table if own == alias else None)
    return found


def _log_scrubbed(db_file: str, before: dict, after: dict, table: str | None) -> None:
    """掃除で消えた用語・例文を、履歴（catalog_history）に「削除」として残す。

    table はこの DB 自身の表を消したときだけ（その表に紐づく用語も消えている）。他 DB への参照を
    落としただけのときは None（用語・例文は消えていないので、DB 全体の用語の差分だけ見る）。
    """
    try:
        from flask import g as _g, has_request_context
        user = getattr(getattr(_g, "user", None), "username", None) if has_request_context() else None
    except Exception:
        user = None
    b_gl, a_gl = catalog.db_glossary(before), catalog.db_glossary(after)
    for term, v in b_gl.items():
        if term not in a_gl:
            catalog_history.add_catalog_change("glossary", "remove", db_file, term, user=user,
                                               before=catalog.strip_lock(v), source="cleanup")
    if table:
        for term, v in catalog.table_glossary(before, table).items():
            catalog_history.add_catalog_change("glossary", "remove", db_file, term, user=user,
                                               table=table, before=catalog.strip_lock(v), source="cleanup")

    def key_of(e):
        return (str(e.get("q") or "").strip(), catalog._norm_sql(str(e.get("sql") or "")))
    left = {key_of(e) for e in (after.get("examples") or []) if isinstance(e, dict)}
    for e in (before.get("examples") or []):
        if isinstance(e, dict) and key_of(e) not in left:
            catalog_history.add_catalog_change("example", "remove", db_file, str(e.get("q") or ""),
                                               user=user, before=catalog.strip_lock(e), source="cleanup")


def _jobs_for(db_name: str, table: str | None) -> list[dict]:
    return [j for j in jobs.list_jobs()
            if j.get("db_file") == db_name and (table is None or j.get("table") == table)]


def _job_text(j: dict) -> str:
    """定期取り込みの1行分。何がどの間隔で入ってくる設定かが分かればよい。"""
    label = jobs.interval_label(j.get("interval_minutes"))
    name = j.get("name") or j.get("table") or "（無題）"
    stopped = "・停止中" if j.get("enabled") is False else ""
    return f"{name}（{j.get('table')} / {label}{stopped}）"


def _orphan_terms(path: Path, table: str) -> list[dict]:
    """この表を消すと「置き場を失う」全体用語を探す（数えるだけ・消さない）。

    自動削除は「SQLに表名が書かれているか」で判定するため、
    列名だけで書かれた式（例: minutes >= 60）はどの表を消しても残る。
    残った式は検証も整合性の警告も効かなくなるので、削除の確認画面で
    「この表の列だけで成立している用語」を人に見せて、判断を委ねる。
    """
    prof = catalog.profile_db(path)
    meta = catalog.load_meta(path)
    all_tables = {t: {c["name"].lower() for c in (v.get("columns") or [])}
                  for t, v in prof["tables"].items()}
    target_cols = all_tables.get(table) or set()
    if not target_cols:
        return []
    others = {t: cols for t, cols in all_tables.items() if t != table}

    def _words(sql: str) -> set:
        bare = re.sub(r"'[^']*'|\"[^\"]*\"", " ", str(sql or ""))
        return {w.lower() for w in re.findall(r"\w+", bare)
                if not w.isdigit()} - _SQL_WORDS

    out = []
    for term, v in catalog.db_glossary(meta).items():
        sql = (v or {}).get("sql") or ""
        if not sql or uses_table(sql, table, db.alias_for(path)):
            continue                      # 表名を書いている式は自動削除の側で扱う
        words = _words(sql)
        if not words or not words <= target_cols:
            continue                      # この表では成立していない式
        if any(words <= cols for cols in others.values()):
            continue                      # 他の表でも成立する＝残しても宙に浮かない
        out.append({"db": path.name,
                    "text": f"{term}（式に表名が無く、この表の列だけで成立しています。"
                            "削除しても自動では消えないため、用語集で見直してください）"})
    return out


def views_using(path: Path, table: str) -> list[str]:
    """その名前を定義の中で使っているビューの名前。

    ビューの土台を消すと、そのビューは壊れたままDBに残る。SQLiteは
    壊れたビューが1つでもあると、無関係な表の ALTER TABLE RENAME まで
    失敗させるので、消す前に必ず気づけるようにする。
    """
    pat = re.compile(r'(?<![\w."])"?' + re.escape(table) + r'"?(?![\w])')
    return sorted(v["name"] for v in importer.list_views(path)
                  if v["name"] != table and pat.search(str(v.get("sql") or "")))


def table_impact(path: Path, table: str) -> dict:
    """テーブルを消したときに巻き添えになるもの。数えるだけ。"""
    alias = db.alias_for(path)
    out = _cleanup_walk(alias, table, apply=False)
    # 「壊れて残るビュー」は、カタログのYAMLではなくDBの中にある。
    # ここに出さないと、消した本人が壊したことに気づけない
    vs = views_using(path, table)
    if vs:
        out["broken_views"] = [{"db": path.name, "text": v} for v in vs]
    out["jobs"] = [{"id": j.get("id"), "name": j.get("name") or j.get("table"),
                    "text": _job_text(j)}
                   for j in _jobs_for(path.name, table)]
    # 利用者が保存したマイロボット（画面側で定義）。消さないが、動かなくなることは伝える
    using = _robots_using(table)
    if using:
        out["robots"] = using
    orphans = _orphan_terms(path, table)
    if orphans:
        out["orphan_terms"] = orphans
    return out


# =============================================================================
# 実際に消す
# =============================================================================

def clean_table(path: Path, table: str, drop_jobs: bool = True) -> dict:
    """テーブルを消したあとの掃除。DROP TABLE 自体は importer 側で済ませておく。"""
    alias = db.alias_for(path)
    done = _cleanup_walk(alias, table, apply=True)
    done["jobs"] = []
    if drop_jobs:
        for j in _jobs_for(path.name, table):
            if jobs.delete_job(j.get("id")):
                done["jobs"].append({"db": path.name,
                                     "text": j.get("name") or j.get("table")})
    # マイロボットは書き換えない（削除には付け替え先が無く、手順のSQLを直しても
    # 中身が本当に消えているので実行できるようにはならない）。ただし「どのロボットが
    # 動かなくなるか」は、消した本人に必ず伝える。下見（table_impact）を見ずに
    # 消す経路もあるので、掃除の結果にも載せる
    using = _robots_using(table)
    if using:
        done["robots"] = using
    # 消えた表を、利用者の「対象から外した表」と結合候補の控えからも落とす。
    # 残すと、同じ名前で取り込み直したときに「その人だけ最初から対象外」になり、
    # 中身を確かめていない古い結合候補が復活する
    off_hit = prefs.drop_from_tables_off(table)
    if off_hit:
        done["prefs"] = [{"db": path.name, "text": f"{off_hit}人の「対象から外した表」から削除"}]
    joins_hit = catalog.drop_join_candidates(path, table)
    if joins_hit:
        done["joins"] = [{"db": path.name, "text": f"結合候補 {joins_hit}件を削除"}]
    # 更新履歴（いつ・どのファイルから取り込んだか）も落とす。残すと、消した表が
    # 履歴にだけ生き残り、取り込み元の一覧でも「もう取り込み済み」と出てしまう
    hist_hit = history.drop_table_from_history(path.name, table)
    if hist_hit:
        done["history"] = [{"db": path.name, "text": f"更新履歴 {hist_hit}件を削除"}]
    # 消した表だけを一覧から下ろす（丸ごと捨てると、次に画面を開いた人が
    # 全部の表を測り直すことになる。本番の672MBでは1回45秒）
    catalog.refresh_profile(path, table)
    # まとまりの最後の表が消えたら、まとまりのメモも片づける
    # （残すと、無いデータの前提だけがAIに渡り続ける）
    if table and "__" in table:
        pref = table.split("__", 1)[0]
        # 名前があるかだけを見る（ここで profile_db を呼ぶと、削除のたびに
        # 全表の列・件数を作り直してしまう）
        names = catalog.object_names(path)
        if not any(t.startswith(pref + "__") for t in names):
            meta = catalog.load_meta_for_edit(path)
            try:
                if pref in (meta.get("groups") or {}):
                    meta["groups"].pop(pref)
                    if not meta["groups"]:
                        meta.pop("groups", None)
                    catalog.save_meta(path, meta)      # 鍵はここで放される
                    done["groups"] = [{"db": path.name, "text": pref}]
            finally:
                catalog.release_meta_lock(path)        # 保存しなかったときの後始末
        else:
            # まとまりはまだ使われているのでメモ本文は勝手に書き換えない。ただし
            # 消した表の名前がメモに残っていると、無いデータの前提がAIに渡り続ける。
            # 消した人がその場で気づけるように、結果に載せる
            memo = str(((catalog.load_meta(path).get("groups") or {})
                        .get(pref) or {}).get("description") or "")
            if table in memo:
                done["memo_warn"] = [{"db": path.name,
                                      "text": f"まとまり「{pref}」のメモに「{table}」が残っています"}]
    return done


def _rename_in_text(text: str, old: str, new: str, others=()) -> str:
    """文の中のテーブル名を境界つきで置き換える（SQL・散文の両方に使う）。

    others … いまDBにあるテーブル名。渡すと、日本語の文の中でも置き換えられる。

    境界をUnicodeの語構成文字（日本語を含む）で見ると、「品質__x」が「高品質__x」の
    一部に一致する事故は防げるが、日本語の説明文の「毎日の品質__claimsは…」のように
    助詞や修飾語がすぐ隣に来るとまったく置き換わらず、旧名が説明の中に残ってしまう。

    そこで others を渡せる場所では、境界は英数字と下線だけで見て、代わりに
    「その位置が、旧名を含むもっと長い別の表名（品質__claims と 高品質__claims、
    売上__日次 と 売上__日次実績）の一部になっていないか」を実名で確かめる。
    others が無いときは、これまでどおり語構成文字の境界で安全側に倒す。
    """
    if not others:
        return re.sub(r"(?<!\w)" + re.escape(old) + r"(?!\w)", new, text)

    related = [o for o in others if o != old and old in o]

    def rep(m):
        start = m.start()
        for o in related:
            i = o.find(old)
            while i >= 0:
                head = start - i
                if head >= 0 and text[head:head + len(o)] == o:
                    return m.group(0)    # 別の表名の一部だった（触らない）
                i = o.find(old, i + 1)
        return new

    return re.sub(r"(?<![A-Za-z0-9_])" + re.escape(old) + r"(?![A-Za-z0-9_])",
                  rep, text)


def _fix_view_refs(conn, old: str, new: str) -> int:
    """本文が old を参照しているビューを、new を参照する形で作り直す。

    ビューの改名は DROP+CREATE なので、それを参照している別のビューは
    旧名のまま取り残されて壊れる（ALTER TABLE RENAME なら SQLite が直す）。
    同じ接続の中で直すので、途中で壊れた状態が外から見えることはない。
    """
    pat = re.compile(r'(?<![\w."])"?' + re.escape(old) + r'"?(?![\w])')
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='view'").fetchall()
    fixed = 0
    for name, sql in rows:
        if name == new or not sql or not pat.search(sql):
            continue
        m = re.search(r"\bAS\b\s*(.+)$", sql, re.S | re.I)
        if not m:
            continue
        body = pat.sub(f'"{new}"', m.group(1).strip())
        conn.execute(f"DROP VIEW {_importer_qi(name)}")
        conn.execute(f"CREATE VIEW {_importer_qi(name)} AS {body}")
        fixed += 1
    return fixed


class RenameNotRolledBack(RuntimeError):
    """改名が途中で失敗し、巻き戻しにも失敗した（名前とカタログが食い違ったまま）。

    呼び出し側は「元に戻しました」と言わずに、この文言をそのまま画面へ出す。
    """


def _rename_object(conn, path: Path, old: str, new: str) -> None:
    """実体の名前を付け替える。表は ALTER、ビューは作り直し。

    SQLite はビューを ALTER できない（view X may not be altered）ので、
    定義を読み直して DROP → CREATE する。ビューは実体を持たないため、
    これで中身は失われない。
    """
    row = conn.execute("SELECT type FROM sqlite_master WHERE name = ?",
                       (old,)).fetchone()
    if row and row[0] == "view":
        body = view_body(path, old)
        if not body:
            raise ImportError_(f"ビュー '{old}' の定義を読めませんでした。")
        conn.execute(f"DROP VIEW {_importer_qi(old)}")
        conn.execute(f"CREATE VIEW {_importer_qi(new)} AS {body}")
        # ALTER TABLE と違い、DROP+CREATE では他のビューの本文が直らない。
        # そのビューを参照している別のビューを、同じ接続の中で作り直す
        # （放っておくと壊れたビューが残り、次の profile_db が落ちる）。
        _fix_view_refs(conn, old, new)
    else:
        try:
            conn.execute(f"ALTER TABLE {_importer_qi(old)} RENAME TO {_importer_qi(new)}")
        except sqlite3.OperationalError as e:
            # SQLite は「壊れたビュー」が1つでもあると、まったく関係のない表の
            # 改名まで断る。そのままだと、いま触っている表とは無関係な名前が
            # 出てきて原因が分からないので、何をすればよいかまで書く
            if "error in view" in str(e):
                raise ValueError(
                    f"このDBに、定義が壊れたビューが残っているため改名できません（{e}）。"
                    "カタログの「ビュー」タブを開くと、動かないビューに印が付いています。"
                    "そのビューを直すか削除してから、もう一度やり直してください。"
                    "（このテーブルはまだ変更していません）") from e
            raise


def rename_table(path: Path, old: str, new: str, *, profile: dict | None = None) -> dict:
    """テーブルを改名し、カタログ・定期取り込み・利用者の選択を全部付け替える。

    まとまりはテーブル名の接頭辞なので、接頭辞を変えれば「まとまりの移動」になる。
    改名しても説明・関連・用語・例文・検算は失われない（削除→取り込み直しとの違い）。
    失敗したら実表とカタログを元に戻す。
    """
    new = importer.safe_name(new, table=True)
    # まとまりの改名（rename_group）は表ごとにここを通る。毎回 profile_db を呼ぶと
    # 表の一覧の作り直しが表の数だけ走る（本番の 700MB では1回45秒なので、
    # 20表のまとまりで15分かかる）。呼び出し側が持っている一覧を使い回せるようにする
    prof = profile if profile is not None else catalog.profile_db(path)
    if old not in prof["tables"]:
        raise ValueError(f"テーブル '{old}' が見つかりません。")
    if "__" not in new.strip("_"):
        raise ValueError("新しい名前は「まとまり__テーブル名」の形にしてください。")
    if new == old:
        raise ValueError("名前が変わっていません。")
    if new in prof["tables"]:
        raise ValueError(f"'{new}' は既にあります。別の名前にしてください。")

    meta_file = catalog.meta_path(path)
    meta_backup = meta_file.read_text(encoding="utf-8") if meta_file.exists() else None

    conn = sqlite3.connect(path, timeout=30)
    try:
        _rename_object(conn, path, old, new)   # 表でもビューでも通る
        conn.commit()
    finally:
        conn.close()

    try:
        # カタログはYAML全文への境界つき置換で一括更新する。表名は十分に固有なので、
        # 説明・SQL・関連の端点・ER配置キーのどこに現れても同じ置き換えでよい。
        # そのあと一度読み直して save_meta に通し、形を正規化して保存する。
        if meta_backup is not None:
            data = yaml.safe_load(_rename_in_text(
                meta_backup, old, new, others=prof["tables"])) or {}
        else:
            data = {}

        # まとまり（接頭辞キー）は名前の一部ではないので、別に面倒を見る。
        # 旧まとまりが空になったらメモを引き継ぐか片づける（削除時と同じ考え方）。
        old_g = old.split("__", 1)[0] if "__" in old else None
        new_g = new.split("__", 1)[0]
        moved_memo = kept_memo = None
        if old_g and old_g != new_g:
            rest = [t for t in prof["tables"] if t != old
                    and t.split("__", 1)[0] == old_g]
            groups = data.get("groups") or {}
            if not rest and old_g in groups:
                if new_g not in groups:
                    groups[new_g] = groups.pop(old_g)   # まとまりごと動いた＝メモも一緒に
                    moved_memo = old_g
                else:
                    # 移動先に既にメモがある。前は旧メモを黙って捨てていたが、
                    # 書いた人にしか復元できないので残す。
                    # 表の無いまとまりとして点検に出るので、そこで判断してもらう
                    kept_memo = old_g
                if groups:
                    data["groups"] = groups
                else:
                    data.pop("groups", None)
        catalog.save_meta(path, data)

        # 定期取り込みの設定（予定の保存と同じ鍵の中で読み書きする。鍵の外でやると、
        # ちょうど動いた定期実行の記録（最後に走った時刻）と取り合いになり、
        # どちらかが消える／改名が元に戻る）
        jobs_hit = 0
        with _jobs_lock:
            items = jobs._read()
            for j in items:
                if j.get("db_file") == path.name and j.get("table") == old:
                    j["table"] = new
                    if j.get("name"):
                        j["name"] = _rename_in_text(str(j["name"]), old, new,
                                                    others=prof["tables"])
                    jobs_hit += 1
            if jobs_hit:
                jobs._write(items)

        # 利用者ごとの「対象から外した表」（好みの保存と同じ鍵を通す）
        prefs_hit = prefs.rename_in_tables_off(old, new)
        # 利用者のマイロボット（手順のSQLと、使う表の一覧）。ここを素通りすると、
        # 表は生きていて名前が変わっただけなのに、次の実行が「表が見つかりません
        # （改名・削除された可能性）」で止まり、作り直しを促してしまう
        robots_hit = _robots_rename_table(old, new, others=prof["tables"])
    except Exception:
        # カタログ側で失敗したら、実表とカタログを元に戻す
        conn = sqlite3.connect(path, timeout=30)
        rolled = True
        try:
            _rename_object(conn, path, new, old)   # 巻き戻しも同じ扱い
            conn.commit()
        except Exception as e2:
            # 巻き戻しも失敗した。名前は新しいまま、カタログだけ古い状態で残る。
            # 「元に戻しました」と言い切ると、管理者は直す必要に気づけない
            rolled = False
            print(f"[catalog] 改名の巻き戻しに失敗しました（{old} → {new} のまま）: {e2}")
        finally:
            conn.close()
        if meta_backup is not None:
            config.write_text_atomic(meta_file, meta_backup)
        catalog.forget(path)
        if not rolled:
            raise RenameNotRolledBack(
                f"改名の途中で失敗し、元に戻せませんでした。表の名前は「{new}」のままです"
                f"（カタログは「{old}」の状態に戻しました）。"
                "画面を読み直して、名前とカタログの食い違いを直してください。") from None
        raise

    # 一覧を更新する（重い「値の分布」は、名前が変わったこの表だけ数え直す）
    catalog.refresh_profile(path, [old, new])
    out = {"old": old, "new": new, "jobs": jobs_hit, "prefs": prefs_hit,
           "robots": robots_hit,
           "memo_moved": moved_memo, "memo_kept": kept_memo, "joins": 0}
    # 「結合を探す」の保存も付け替える（探し直さなくて済むように）。
    # ここまでで改名は確定しているので、ここが失敗しても巻き戻さない。
    # 例外をそのまま上げると「元に戻しました」と嘘を言うことになるので、
    # 付け替えられなかったことだけを伝える（候補は探し直せば作れる）
    try:
        out["joins"] = catalog.rename_join_candidates(path, old, new)
    except Exception as e:
        print(f"[catalog] 結合候補の付け替えに失敗しました（改名は完了）: {e}")
        out["joins_error"] = ("結合候補の付け替えだけできませんでした"
                              "（「結合を探す」で作り直せます）。")
    # 更新履歴のテーブル名も付け替える（改名は確定済みなので、失敗しても戻さない）
    try:
        out["history"] = history.rename_table_in_history(path.name, old, new)
    except Exception as e:
        print(f"[history] 更新履歴の付け替えに失敗しました（改名は完了）: {e}")
    return out


def rename_group(path: Path, old_key: str, new_key: str) -> dict:
    """まとまりのキー（表名の接頭辞）を、配下の全テーブルごと改名する。"""
    # 整形（safe_name）は __ を _ に潰すので、検査は生の入力に対して行う
    if "__" in str(new_key or ""):
        raise ValueError("まとまりのキーには「__」を含められません。")
    # 代わりの名前（既定の "col"）を使わせない。使うと、記号だけの入力が
    # "col" になって次の検査を素通りし、まとまりが col に改名されてしまう
    new_key = importer.safe_name(new_key, "")
    if not new_key:
        raise ValueError("まとまりのキーを入力してください。")
    if new_key == old_key:
        raise ValueError("キーが変わっていません。")
    prof = catalog.profile_db(path)
    members = sorted(t for t in prof["tables"]
                     if t.split("__", 1)[0] == old_key and "__" in t)
    if not members:
        raise ValueError(f"まとまり '{old_key}' の表がありません。")
    # 先に衝突を全部確かめてから始める（途中で止まると半端になるため）
    views = {v["name"] for v in list_views(path)}
    for t in members:
        target = new_key + "__" + t.split("__", 1)[1]
        if target in prof["tables"]:
            raise ValueError(f"'{target}' が既にあるため、まとめて改名できません。")
        # ビューは作り直しで改名する。定義を読めないものが混ざっていたら
        # 手前で止める（1つでも落ちると、まとまりが2つに割れたまま残るため）
        if t in views and not view_body(path, t):
            raise ValueError(f"ビュー '{t}' の定義を読めないため、まとめて改名できません。")
    renamed = []
    # 表の一覧は先に取った prof を使い回す（表ごとに作り直すと、20表のまとまりで
    # 作り直しが20回走る）。改名するたびに名前だけ手元で入れ替えておく
    work = dict(prof)
    work["tables"] = dict(prof["tables"])
    for t in members:
        target = new_key + "__" + t.split("__", 1)[1]
        r = rename_table(path, t, target, profile=work)
        work["tables"][target] = work["tables"].pop(t, {})
        renamed.append({"old": r["old"], "new": r["new"]})
    # ここで丸ごと捨てない。rename_table が1表ずつ一覧を直しているので、
    # 捨てると次に画面を開いた人が全部を測り直すことになる（本番では45秒）
    return {"renamed": renamed, "count": len(renamed)}


#: 画面に出すときの見出し。キーの順にそのまま並べる。
LABELS = {
    "own_tables": "テーブルと中のデータ",
    "tools": "AIに配るツール（SQLがこの表を使っているもの）",
    "tables": "テーブルの説明",
    "relationships": "関連（ER図の線）",
    "glossary": "業務用語",
    "examples": "質問とSQLの例文",
    "checks": "検算ルール",
    "er_layout": "ER図の配置",
    "groups": "まとまりのメモ",
    "jobs": "定期取り込みの設定",
    "robots": "利用者のマイロボット（消すと実行できなくなります。設定は残ります）",
    "prefs": "利用者の「対象から外した表」",
    "joins": "「結合を探す」で作った結合候補",
    "history": "取り込みの更新履歴",
    "orphan_terms": "自動では消えない用語（表名の無いSQL式）",
    "memo_warn": "まとまりのメモに残る、この表の名前（手で直してください）",
    "broken_views": "これを使っているビュー（消すと動かなくなります）",
    "removed": "削除したファイル",
}


def summarize(impact: dict) -> list[dict]:
    """{キー: [{db, text}]} を画面用の並びにする。空の項目は落とす。"""
    return [{"key": k, "label": LABELS.get(k, k), "items": impact[k]}
            for k in LABELS if impact.get(k)]


# ==========================================================================
# ===== AI・分析（brain.py）を読み込む
# ==========================================================================
# ここより上が「土台・データ」、ここより下が「画面」。
# その境目で brain.py を読み込む。brain の中の `import db` や
# `catalog.load_meta()` は、上で登録した別名を通ってここへ戻ってくる。
#
# 順番に意味がある。brain より先にデータ層を定義しておかないと、
# brain の読み込み中に「まだ無い名前」を見に行くことになる。
import brain  # noqa: E402,F401

# brain 側にある名前を、このファイルからも裸で使えるようにする。
# （画面のコードが llm.xxx / tools.xxx と書けるのは、brain が自分自身を
#   それらの名前で sys.modules に登録しているため）
import excel  # noqa: E402,F401
import exports  # noqa: E402,F401
import usage  # noqa: E402,F401
from custom_tools import builtin_overrides  # noqa: E402,F401


# ==========================================================================
# ===== 元 web.py（Flask ルーティング・画面）
# ==========================================================================
"""web.py — Flaskアプリ本体と全画面（元: web/ の11モジュール）。

元は以下のファイルに分かれていた。中身は変えずに1つにまとめている:
  web/filestore.py
  web/helpers.py
  web/auth_bp.py
  web/chat_bp.py
  web/catalog_bp.py
  web/import_bp.py
  web/mail_bp.py
  web/models_bp.py
  web/knowledge_bp.py
  web/table_bp.py
  web/api_bp.py
  web/__init__.py

"""

import sys as _sys





from flask import render_template_string

# 元 templates/403.html（1画面だけの部品なのでコードに内蔵）
_TPL_403 = """{% extends "base.html" %}
{% block title %}権限がありません — {{ app_title }}{% endblock %}
{% block heading %}権限がありません{% endblock %}
{% block subheading %}この画面は管理者だけが開けます。{% endblock %}

{% block body %}
<div class="content">
  <div class="card">
    <div class="alert alert--warn">
      データカタログ・データ取り込み・モデル設定・メール設定は、変更すると
      ほかの利用者にも影響するため、管理者のみが開けます。
    </div>
    <div class="card__desc mt">
      必要な場合は管理者に依頼してください。いま
      <b>{{ user.display_name or user.username }}</b>でログインしています。
    </div>
    <div class="row mt">
      <a class="btn btn--primary" href="{{ url_for('chat.index') }}">マイエージェントに戻る</a>
    </div>
  </div>
</div>
{% endblock %}
"""

# ==========================================================================
# ===== 元 web/filestore.py
# 生成ファイル（Excel/CSV/テキスト）の一時置き場。
#
# ツールが作るのはバイト列なので、ブラウザに渡すには一度サーバ側に置いて
# ダウンロードURLを発行する必要がある。ディスクには書かない（Streamlit版と同じ方針）。
# ==========================================================================
import secrets
import threading
from collections import OrderedDict

_MAX_ITEMS = 200          # 保持する本数。古いものから捨てる
_fs_lock = threading.Lock()
_files: OrderedDict[str, dict] = OrderedDict()


def _fs_put(data: bytes, filename: str, mime: str, owner: str,
            trusted: bool = False, label: str = "") -> str:
    """trusted は「サーバ側の処理が作ったファイル」の印（スクレイピングの出力）。
    利用者のPCから来たアップロードと区別し、取り込みの受け入れ判定で使う。
    label は履歴に残す出どころ（例「スクレイピング: x.py → a.xlsx」）。"""
    token = secrets.token_urlsafe(16)
    with _fs_lock:
        _files[token] = {"data": data, "filename": filename, "mime": mime, "owner": owner,
                         "trusted": bool(trusted), "label": label}
        while len(_files) > _MAX_ITEMS:
            # 全体で古い順に捨てると、たくさん出した人のせいで、別の人の
            # 送信待ちの画像や取り込み待ちのファイルが消える（押した瞬間に
            # 「見つかりません」になる）。いちばん多く預けている人の、
            # いちばん古いものから捨てる
            counts: dict = {}
            for v in _files.values():
                counts[v.get("owner", "")] = counts.get(v.get("owner", ""), 0) + 1
            worst = max(counts.items(), key=lambda kv: kv[1])[0]
            for t, v in _files.items():
                if v.get("owner", "") == worst:
                    _files.pop(t)
                    break
            else:
                _files.popitem(last=False)
    return token


def _fs_get(token: str, owner: str) -> dict | None:
    """本人が作ったファイルだけ返す（URLを推測されても他人のものは渡さない）。"""
    with _fs_lock:
        item = _files.get(token)
    if item is None or item["owner"] != owner:
        return None
    return item


# ==========================================================================
# ===== 元 web/helpers.py
# 画面まわりの共通処理: ログイン状態・スコープ・描画用の変換。
# ==========================================================================
import functools
import json
import re
from pathlib import Path

from flask import g, jsonify, redirect, render_template, request, session, url_for

import auth
import catalog
import config
import db

_USER_KEY = "user"


# --- ログイン -----------------------------------------------------------------

def load_user_into_context():
    """毎リクエストの冒頭でログイン中のユーザーを復元する。

    古い形のセッション（項目が増える前に入ったもの）が残っていても落ちないように、
    知っている項目だけを渡す。そのまま **data すると、項目を1つ増やした日に
    ログイン中の全員が全ページ 500 になる（本人はログインし直すまで直せない）。
    """
    data = session.get(_USER_KEY)
    if not isinstance(data, dict):
        g.user = None
        return
    # 利用者の一覧が、ログインしたあとに書き換わっていたら確かめ直す。
    # 確かめないと、消された人・管理者から外された人のログインが、ブラウザを
    # 閉じるまで（何日も開きっぱなしなら何日でも）そのまま効き続ける。
    # 一覧が変わっていなければ何もしない（毎回ファイルを読まない）。
    # 版を持っていないセッション（この仕組みを入れる前にログインした分）は対象外。
    try:
        seen, now_v = data.get("uv"), auth.users_version()
        if seen is not None and now_v is not None and seen != now_v:
            name = str(data.get("username") or "")
            if auth.known_now(name) is False:
                print(f"[auth] 利用者の一覧から消えたため、ログインを解きました: {name}")
                session.pop(_USER_KEY, None)
                g.user = None
                return
            groups = auth.groups_now(name)
            data = {**data, "uv": now_v}
            if groups is not None:                # 確かめられたときだけ、いまの権限にする
                data["groups"] = list(groups)
                data["is_admin"] = auth.AUTH_ADMIN_GROUP in groups
            session[_USER_KEY] = data
    except Exception as e:                        # 確かめられなくても、いまの状態で続ける
        print(f"[auth] ログインの確かめ直しに失敗しました（続行）: {e}")
    try:
        g.user = auth.User(username=str(data.get("username") or ""),
                           display_name=str(data.get("display_name") or ""),
                           groups=list(data.get("groups") or []),
                           is_admin=bool(data.get("is_admin")))
    except Exception as e:                    # 想定外の中身。ログインし直してもらう
        print(f"[auth] セッションを読めませんでした（ログインし直しになります）: {e}")
        session.pop(_USER_KEY, None)
        g.user = None


def login_user(user: auth.User) -> None:
    # uv … ログインした時点の利用者一覧の版（load_user_into_context が確かめ直しに使う）
    session[_USER_KEY] = {"username": user.username, "display_name": user.display_name,
                          "groups": list(user.groups), "is_admin": user.is_admin,
                          "uv": auth.users_version()}
    session.permanent = False


def logout_user() -> None:
    session.clear()


def login_required(view):
    @functools.wraps(view)
    def wrapped(*a, **kw):
        if g.get("user") is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "ログインしてください。"}), 401
            return redirect(url_for("auth.login", next=request.path))
        return view(*a, **kw)
    return wrapped


def admin_required(view):
    """管理者だけが通れる。ログインしていなければログイン画面へ。

    データカタログ・データ取り込み・メール設定は、間違えると全員に影響が出る
    （AIの回答の土台、DBの中身、送信先）ので、閲覧も含めて管理者に限る。
    画面側でメニューを隠すだけでは、URLを直に叩かれると素通りしてしまう。
    """
    @functools.wraps(view)
    def wrapped(*a, **kw):
        user = g.get("user")
        if user is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": "ログインしてください。"}), 401
            return redirect(url_for("auth.login", next=request.path))
        if not user.is_admin:
            if request.path.startswith("/api/"):
                return jsonify({"error": "この操作は管理者のみです。"}), 403
            return render_template_string(_TPL_403), 403
        return view(*a, **kw)
    return wrapped


def _body() -> dict:
    """POSTのJSON本文を辞書として受け取る。

    本文がJSONとして読めなければ Flask が先に400を返す。ただし
    "文字列" や [] のような「JSONではあるが辞書ではない」本文は素通りするので、
    そのまま .get を呼ぶと AttributeError になり、英語の500ページが出る。
    ここで空の辞書に均して、以降は「入っていない」と同じ扱いにする。
    """
    b = request.json
    return b if isinstance(b, dict) else {}


#: 静的ファイル（CSS/JS）の版。中身のハッシュを URL に ?v= で付け、更新したら必ず新しい URL になるようにする
#: （ブラウザが古い app.js を使い続けると、画面に新しいボタンはあるのに押しても何も起きない、が起きる）
_STATIC_VERSION = hashlib.md5("".join(STATIC_FILES[k] for k in sorted(STATIC_FILES)).encode("utf-8")).hexdigest()[:10]


def inject_globals() -> dict:
    """全テンプレートで使う値。"""
    return {"user": g.get("user"), "app_title": config.APP_TITLE,
            "app_tagline": getattr(config, "APP_TAGLINE", ""),
            "memory_feature": bool(memory_settings()["enabled"]),
            "nav": request.endpoint or "", "static_v": _STATIC_VERSION}


# --- 分析スコープ（どのDBのどのテーブルを見るか） --------------------------------

def db_files() -> list[Path]:
    return db.list_db_files()


def build_scope(selection: dict) -> list[dict]:
    """{DBファイル名: [テーブル名, ...]} から scope を組み立てる。

    scope は tools/llm がそのまま受け取る形式。
    """
    files = {f.name: f for f in db_files()}
    chosen = [files[n] for n in selection if n in files]
    aliases = db.aliases_for(chosen)
    scope = []
    for f, alias in zip(chosen, aliases):
        prof = catalog.profile_db(f)
        available = list(prof["tables"].keys())
        want = [t for t in (selection.get(f.name) or available) if t in available]
        scope.append({"path": str(f), "alias": alias, "name": f.name,
                      "tables": want or available, "meta": catalog.load_meta(f)})
    return scope


def dbs_in_sql(sql: str, scope: list[dict]) -> list[dict]:
    """SQLが名前を挙げているDBを、SQLに出てくる順で返す。

    例文の保存先を決めるのに使う。例文はDBごとのファイルに残すので、
    複数のDBを選んでいても「このSQLはどのDBのものか」を決める必要がある。
    DBをまたぐSQLでは、主となるFROM句のDB（最初に出てくるもの）が先頭に来る。
    """
    def first_hit(pattern: str) -> int | None:
        m = re.search(pattern, sql, re.IGNORECASE)
        return m.start() if m else None

    # まずは「エイリアス.テーブル」の形で探す
    found = []
    for s in scope:
        alias = s.get("alias") or ""
        pos = first_hit(r'(?<![\w."])' + re.escape(alias) + r'\s*\.') if alias else None
        if pos is not None:
            found.append((pos, s))
    if found:
        found.sort(key=lambda t: t[0])
        return [s for _, s in found]

    # 修飾されていないSQL（DBを1つしか選んでいないときにAIが書く形）。
    # テーブル名で当てにいく。列名と紛れることがあるので、あくまで最後の手段。
    hits = []
    for s in scope:
        for t in (s.get("tables") or []):
            pos = first_hit(r'(?<![\w."])' + re.escape(t) + r'(?![\w"])')
            if pos is not None:
                hits.append((pos, s))
                break
    hits.sort(key=lambda t: t[0])
    out = []
    for _, s in hits:
        if s not in out:
            out.append(s)
    return out


#: 直前が「AS」（列や式に付けた別名の書き方）
_AS_BEFORE = re.compile(r"(?i)\bAS\s*\Z")


def tables_in_sql(sql: str, scope: list[dict], limit: int = 6) -> list[dict]:
    """SQLが触れているテーブルを {db, table} で返す。

    チャットからデータカタログの該当テーブルへ飛ぶリンクを作るのに使う。
    「この列が何なのか分からない」とAIが言ったときに、その場で説明を
    書きに行けるようにするためのもの。
    """
    flat = str(sql or "").replace('"', "")       # "orders" のような引用符を外して見る
    out, seen = [], set()
    for s in scope:
        alias = str(s.get("alias") or "")
        for t in (s.get("tables") or []):
            name = str(t)
            qualified = (alias and re.search(
                r'(?<![\w.])' + re.escape(alias) + r'\s*\.\s*' + re.escape(name) + r'(?![\w])',
                flat, re.IGNORECASE))
            # 列の別名（SELECT 1 AS orders / AS "orders"）は表を使っていない。
            # 数えると、マイロボットが使っていない表まで「使う表」に入り、その表を
            # 消しただけで「表が見つかりません」と止まってしまう
            bare = any(not _AS_BEFORE.search(flat[:m.start()])
                       for m in re.finditer(r'(?<![\w.])' + re.escape(name) + r'(?![\w])',
                                            flat, re.IGNORECASE))
            if not (qualified or bare):
                continue
            key = (s.get("name"), name)
            if key not in seen:
                seen.add(key)
                out.append({"db": s.get("name"), "table": name})
    return out[:limit]

#: 最初の画面に出す例文の上限。多すぎると選べない。
_EXAMPLE_LIMIT = 6


def scope_starters(scope: list[dict]) -> dict:
    """まだ何も話していない画面に出す「取っ掛かり」。

    例文はカタログ（各DBの .meta.yaml の examples）から取る。固定の例文を
    持たないのは、DB構成が変われば必ず嘘になるため。チャットの
    「この質問とSQLを例文として保存」で貯まるので、使うほど増えていく。

    未登録のDBでは代わりに選択中のテーブル名を出す。空のままだと
    「何を聞けるのか」の手がかりが無くなるため。
    """
    examples, tables = [], []
    for s in scope:
        for ex in (s.get("meta", {}).get("examples") or []):
            q = str(ex.get("q") or "").strip()
            if q and q not in examples:
                examples.append(q)
        tables.extend(s.get("tables") or [])
    return {"examples": examples[:_EXAMPLE_LIMIT], "tables": tables[:12]}


# --- 描画用アイテムの変換 --------------------------------------------------------

def jsonable(value):
    """JSONに載らない値（bytes / datetime など）を落として文字列にする。"""
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, float):
        # NaN / inf は JSON に無い（Excel の空セルは pandas で NaN になる）。
        # そのまま dumps すると "NaN" という不正なJSONになり、ブラウザ側で読めない。
        return None if (value != value or value in (float("inf"), float("-inf"))) else value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    return str(value)


def render_item_for_web(item: dict) -> dict:
    """tools.dispatch が返す描画アイテムを、ブラウザに渡せる形へ。

    - グラフは plotly の JSON にしてクライアントで描く
    - ファイルは中身をサーバ側に預け、ダウンロードURLだけ渡す
    """
    import charts

    kind = item.get("kind")
    out = {k: jsonable(v) for k, v in item.items() if k not in ("data", "sheets")}

    if kind in ("chart", "chart_dual"):
        try:
            fig = (charts.build_dual_figure(item) if kind == "chart_dual"
                   else charts.build_figure(item))
            out["figure"] = json.loads(fig.to_json())
            out["kind"] = "chart"
        except Exception as e:
            out["kind"] = "error"
            out["message"] = f"グラフを描けませんでした: {e}"
    elif kind == "report_doc":
        # 節ごとのグラフはここで figure に変換する（画面はそのまま描くだけ）
        out["sections"] = []
        for s in item.get("sections") or []:
            sec = {k: v for k, v in s.items() if k != "chart"}
            if s.get("chart"):
                try:
                    fig = charts.build_figure(s["chart"])
                    sec["figure"] = json.loads(fig.to_json())
                except Exception as e:
                    sec["chart_error"] = f"グラフを描けませんでした: {e}"
            out["sections"].append(jsonable(sec))
    elif kind == "file":
        sheets = item.get("sheets") or []
        out["sheets"] = [{"name": s.get("name"), "columns": jsonable(s.get("columns")),
                          "rows": jsonable((s.get("rows") or [])[:20]),
                          "total": len(s.get("rows") or [])} for s in sheets]
    return out


# ==========================================================================
# ===== 元 web/auth_bp.py
# ログイン / ログアウト。認証の中身は auth.py のプロバイダに任せる。
# ==========================================================================
from flask import Blueprint, flash, g, redirect, render_template, request, url_for

import auth


bp_auth = Blueprint("auth", __name__)


@bp_auth.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user") is not None:
        return redirect(url_for("chat.index"))

    setup_needed = False
    try:
        provider = auth.get_provider()
        # 常設の管理者で入れるなら、ユーザー未登録でも詰まらない
        if (provider.name == "local" and not auth.admin_enabled()
                and not (auth.load_users_file().get("users") or [])):
            setup_needed = True
    except auth.AuthError as e:
        return render_template("login.html", fatal=str(e))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        # 総当たり対策の足止め。同じ利用者名・同じ接続元の失敗だけを数えるので、
        # 隣の人が間違えても自分は止まらない（社内なので締め出しはせず、待てば再開する）
        src = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
        wait = auth.login_blocked_for(username, src) if username else 0
        if wait:
            flash(f"続けて間違えたため、しばらく受け付けません（約{max(1, wait // 60)}分後にもう一度）。",
                  "error")
            print(f"[auth] 連続失敗で足止め: {username}（{src}）あと {wait} 秒")
        elif not username or not password:
            flash("ユーザー名とパスワードを入力してください。", "warning")
        else:
            try:
                user = auth.authenticate(username, password)
            except auth.AuthError as e:
                flash(f"認証できませんでした: {e}", "error")
            else:
                if user is None:
                    auth.note_login_failure(username, src)
                    flash("ユーザー名またはパスワードが違います。", "error")
                else:
                    auth.note_login_success(username, src)
                    login_user(user)
                    # ログイン後の行き先は、このアプリの中の道だけ許す。
                    # "//どこか" や "/\\どこか" は、ブラウザが外のサイトとして扱う
                    # （社内の画面に見せかけて外へ飛ばせるので弾く）
                    nxt = request.args.get("next") or url_for("chat.index")
                    safe = (nxt.startswith("/") and not nxt.startswith("//")
                            and not nxt.startswith("/\\") and "\\" not in nxt[:2])
                    return redirect(nxt if safe else url_for("chat.index"))

    return render_template("login.html", setup_needed=setup_needed)


@bp_auth.post("/logout")
def logout():
    logout_user()
    return redirect(url_for("auth.login"))


# ==========================================================================
# ===== 元 web/chat_bp.py
# チャット画面とエージェントループ。
#
# Streamlit 版との違いは状態の置き場所だけで、流れは同じ。
#   質問 → LLM → tool_calls があれば実行 → 結果を返して再度LLM → 最終回答
#
# 会話の実体は chats.py（ユーザーごとのファイル）に置く。
# 使うモデルの選択は prefs.py に置く（ログアウトしても残す）。
# 対象データはユーザーが選ばず、質問ごとに _auto_scope が決める。
# セッションに持つのは「いまどの会話を開いているか」だけ。
# ==========================================================================
import json
from pathlib import Path

from flask import (Blueprint, Response, g, jsonify, render_template, request,
                   session, stream_with_context)

import catalog
import catalog_history
import chats
import config
import custom_tools
import db
import jobs
import llm
import mailer
import models
import rag
import results
import tools
import verify


bp_chat = Blueprint("chat", __name__)

TOOL_LABELS = {
    "run_sql_query": "SQL実行 (SELECT)",
    "search_knowledge_base": "社内文書の検索",
    "who_am_i": "ログイン中の利用者",
    "plot_chart": "グラフ描画",
    "plot_dual_axis": "2軸グラフ描画 (棒+折れ線)",
    "plot_comparison": "グラフ描画（比較）",
    "plot_trend": "グラフ描画（推移）",
    "plot_composition": "グラフ描画（構成）",
    "plot_distribution": "グラフ描画（分布）",
    "plot_relationship": "グラフ描画（関係）",
    "plot_kpi": "グラフ描画（指標）",
    "pivot_table": "クロス集計",
    "analyze_stats": "統計分析",
    "export_excel": "Excel作成",
    "export_csv": "CSV作成",
    "export_text": "テキスト作成",
    "export_pptx": "PowerPoint作成",
    "export_docx": "Word作成",
    "build_report": "レポート作成",
    "compare_periods": "期間の比較",
    "data_quality": "データ品質チェック",
    "detect_anomalies": "異常検知",
    "funnel_analysis": "ファネル分析",
    "cohort_analysis": "コホート分析",
    "market_basket": "併売分析",
    "survival_analysis": "生存時間分析",
    "explore_import_files": "取り込み元ファイルの調査",
    "describe_table": "テーブル詳細の確認",
    "show_er_diagram": "ER図の表示",
    "open_table": "テーブル全体を開く",
    "hypothesis_test": "仮説検定",
    "regression": "回帰分析",
    "distribution_analysis": "分布の分析",
    "forecast": "予測",
    "timeseries_analysis": "時系列分析",
    "monte_carlo_simulation": "モンテカルロ・シミュレーション",
    "scenario_analysis": "シナリオ分析",
    "bootstrap_estimate": "信頼区間の推定",
    "clustering": "クラスタ分析",
    "abc_analysis": "ABC分析",
    "find_mail_recipients": "宛先の検索",
    "compose_email": "メールの下書き",
    "analyze_usage": "利用状況の分析",
    "propose_glossary_term": "用語登録の提案",
    "propose_example": "例文登録の提案",
    "report_gap": "足りないものの報告",
}


# =============================================================================
# 画面
# =============================================================================

def table_groups_for(tables: list[dict], groups_meta: dict | None = None) -> tuple[list[dict], bool]:
    """表を「元DB名__表名」の接頭辞でまとめる（サイドバーとカタログ共用）。

    戻り値は (groups, grouped)。grouped=False のときは束ねる意味がない
    （規約に沿う表が2グループ未満）ので、呼び出し側はフラット表示にする。
    見出しは接頭辞そのもの、メモは meta の groups（db_groups の戻り）から引く。
    表は名前順に並んでいる前提で、接頭辞の変わり目で束ねるだけ。
    """
    gmeta = groups_meta or {}
    groups: list[dict] = []
    for t in tables:
        gkey = t["name"].split("__", 1)[0] if "__" in t["name"] else None
        if groups and groups[-1]["key"] == gkey:
            groups[-1]["tables"].append(t)
        else:
            info = gmeta.get(gkey) or {}
            groups.append({"key": gkey,
                           "memo": info.get("description") or "",
                           "tables": [t]})
    grouped = len([g for g in groups if g["key"]]) >= 2
    return groups, grouped


@bp_chat.get("/", endpoint="index")
@login_required
def chat_index():
    # このアプリはDBを常に1つだけ持つ。サイドバーに出すのは
    # 「どんなデータ（テーブル）があるか」だけで、DBという概念は見せない。
    files = db.list_db_files()
    data = None
    if files:
        f = files[0]
        meta = catalog.load_meta(f)
        prof = catalog.profile_db(f)
        tmeta = meta.get("tables") or {}
        # 名前にマウスを乗せたときに出す説明。カタログに書いた内容が
        # そのままAIの理解になるので、見る側にも同じ説明が見えている方がよい。
        off = set(rag.excluded_tables(g.user))
        tables = [{"name": t,
                   "type": info.get("type") or "table",     # table / view（サイドバーの見分け）
                   "description": (tmeta.get(t) or {}).get("description") or "",
                   "rows": info.get("row_count"),
                   "columns": len(info.get("columns") or []),
                   "on": t not in off}
                  for t, info in prof["tables"].items()]
        # 設定どおりに更新できていない定期取り込み → テーブル名に警告マーク
        problems = jobs.problems_by_table()
        marks = []
        for t in tables:
            ps = problems.get((f.name, t["name"]))
            if ps:
                t["problem"] = "／".join(p["message"] for p in ps)
                marks.append(t["name"])
        groups, grouped = table_groups_for(tables, catalog.db_groups(meta))
        data = {"db": f.name,
                "groups": groups, "grouped": grouped, "total": len(tables),
                "on_count": sum(1 for t in tables if t["on"]),
                # カタログが読めていないことも、ここに出す（同じ帯を使う）
                "problem": "／".join(x for x in [
                    (f"定期取り込みが設定どおりに動いていません: {'、'.join(marks)}"
                     if marks else ""),
                    catalog.meta_broken_note(),
                ] if x)}
    return render_template(
        "chat.html",
        data=data,
        knowledge=knowledge_prefs_payload(),
        chat_id=session.get("chat_id"),
        history=_history_rows(g.user),
        folder_out=importer.output_dir_status()["ok"],
        memory=memory_payload(g.user),
        robot_sched_vocab=_robot_sched_vocab(),
        robot_min_hours=robot_settings()["min_interval_hours"],
        chat_display=chat_display(),          # 会話の中の枠を畳むか（管理者の決めごと）
        can_contribute=_may_contribute_catalog(),   # 登録カードのボタンを出す人か
        mail_allowed=_mail_allowed(),         # 知らせ先の候補（管理者が許可した宛先）
        scheduler_on=scheduler.is_running(),
        starters=scope_starters(build_scope({f.name: [] for f in db.list_db_files()})),
        llm_ready=llm.is_configured(),
        placeholder=config.APP_INPUT_PLACEHOLDER,
        auto_download=config.AUTO_DOWNLOAD,
    )


# =============================================================================
# モデルの選択と画像
# =============================================================================

@bp_chat.get("/api/models")
@login_required
def list_models():
    # 取り直し（refresh）は管理者だけ。全員で1つの控えを共有しているので、
    # 誰でも消せると、APIへの問い合わせを何度も起こせてしまう
    # （一般利用者が見る一覧は控えのままで十分。中身は同じ）
    return jsonify(models.status(g.user,
                                 refresh=(request.args.get("refresh") == "1"
                                          and _is_admin())))


@bp_chat.post("/api/models")
@login_required
def choose_model():
    try:
        models.choose(g.user, _body().get("model", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, **models.status(g.user)})


@bp_chat.post("/api/chat/image")
@login_required
def upload_image():
    """画像を1枚受け取り、送信待ちとして預かる。

    ここではLLMに送らない。実際に送るのは、その画像を付けて質問したとき。
    """
    f = request.files.get("file")
    if f is None:
        return jsonify({"error": "画像が選ばれていません。"}), 400
    if not models.is_vision(models.current(g.user)):
        return jsonify({"error": "いま選ばれているモデルは画像を扱えません。"
                                 "画像に対応したモデルに切り替えてください。"}), 400
    mime = (f.mimetype or "").lower()
    if mime not in llm.IMAGE_MIMES:
        return jsonify({"error": f"この形式は送れません（{mime or '不明'}）。"
                                 "PNG / JPEG / GIF / WebP を使ってください。"}), 400
    data = f.read()
    limit = int(config.IMAGE_MAX_MB * 1024 * 1024)
    if len(data) > limit:
        return jsonify({"error": f"画像が大きすぎます（{len(data) / 1024 / 1024:.1f}MB）。"
                                 f"{config.IMAGE_MAX_MB:.0f}MB以下にしてください。"}), 400
    if not data:
        return jsonify({"error": "中身が空の画像です。"}), 400

    token = _fs_put(data, f.filename or "image.png", mime, g.user.username)
    return jsonify({"ok": True, "token": token, "filename": f.filename or "image.png",
                    "mime": mime, "size": len(data),
                    "url": f"/api/file/{token}"})


def _images_from(tokens: list) -> tuple[list, list]:
    """預かった画像を、LLMに渡せる形（base64）にする。

    戻り値は (LLM用, 画面表示用)。
    """
    import base64
    send, show = [], []
    for t in (tokens or [])[: config.IMAGE_MAX_COUNT]:
        item = _fs_get(str(t), g.user.username)
        if item is None:
            continue
        send.append({"mime": item["mime"],
                     "b64": base64.b64encode(item["data"]).decode("ascii")})
        show.append({"filename": item["filename"], "mime": item["mime"],
                     "size": len(item["data"]), "url": f"/api/file/{t}"})
    return send, show


# =============================================================================
# 会話の読み書き
# =============================================================================

def _hold_chat(cid) -> None:
    """この会話を、いまの要求が終わるまで自分のものにする。

    読んでから書き戻すまでの間に、同じ会話への別の送信が割り込むと、
    片方のやり取りがまるごと消える。ここで待たせて順番にする。
    離すのは _release_chat（要求の終わりに必ず呼ばれる。要求の後始末なので、
    途中で例外が出ても、応答を流し終えたあとでも必ず通る）。

    待ちきれないときは、鍵を持たないまま進めずに断る。進めると、読んでから
    書き戻すまでの間に相手が書き戻し、そのやり取りがまるごと消える
    （鍵がある意味が無くなる）。断れば、利用者はもう一度押すだけで済む。
    """
    if not cid or getattr(g, "_chat_lock", None) is not None:
        return
    lk = chats.lock_for(g.user, cid)
    if lk.acquire(timeout=config.CHAT_LOCK_WAIT_SEC):
        g._chat_lock = lk
        return
    print(f"[chat] 会話 {cid} の順番待ちが {config.CHAT_LOCK_WAIT_SEC}秒を超えました。断ります。")
    raise _TurnError("この会話はいま別の送信を処理しています"
                     f"（{config.CHAT_LOCK_WAIT_SEC}秒待っても終わりませんでした）。"
                     "少し待ってから、もう一度お試しください。", status=503)


def _release_chat(_exc=None) -> None:
    """要求の終わりに、会話の鍵を返す。"""
    lk = getattr(g, "_chat_lock", None)
    if lk is not None:
        g._chat_lock = None
        try:
            lk.release()
        except RuntimeError:
            pass


def _load_current() -> dict:
    """いま開いている会話。無ければ新規の空会話。

    読んだ時点でこの会話の鍵を取る。書き戻すまで他の送信を待たせるため。

    どの会話に書くかは、画面が本文の chat_id で指定してくる（null は「新しい会話」）。
    セッションの目印はブラウザに1つしか持てないので、これが無いとタブを2つ開いた
    ときに「最後に開いた会話」へ書き込んでしまう（巻き戻しでは別の会話を削る）。
    指定が無い本文（古い画面・ロボットからの実行）は、今までどおりセッションを見る。
    """
    body = _body()
    if "chat_id" in body:
        cid = str(body.get("chat_id") or "") or None
    else:
        cid = session.get("chat_id")
    if cid:
        _hold_chat(cid)
        chat = chats.load_chat(g.user, cid)
        if chat:
            return chat
        # ファイルはあるのに読めない（壊れている）。ここで黙って新しい会話に
        # すり替えると、続きのつもりで書いた質問が別の会話に入り、元の会話は
        # 一覧に残ったまま中身だけ見えない、という分かりにくい状態になる。
        # 会話を開くとき（/api/chat/open）と同じ理由の返し方に揃える
        if chats._chat_file(g.user, cid).exists():
            raise _TurnError("この会話のファイルが読めませんでした。"
                             "会話の一覧から開き直してください"
                             "（管理者に知らせると、控えから戻せる場合があります）。",
                             status=409, broken=True)
    return {"id": None, "title": "", "created_at": "", "messages": [], "render_log": []}


def _persist(chat: dict) -> dict:
    # 新しい会話は、何か話すまでファイルを作らない。
    # 既にある会話は空になっても保存する（巻き戻しで全部消したときに、
    # 保存済みの古いやり取りが復活してしまうため）。
    if not chat["render_log"] and not chat.get("id"):
        return chat
    if not chat.get("id"):
        chat["id"] = chats.new_id()
        # 新しい会話はここで初めてIDが決まる。以後の書き戻しも直列にする
        _hold_chat(chat["id"])
    # db_names は「この会話で実際にSQLが触ったDB」。開いて続きを聞いたときに
    # 同じDBをスコープへ残すために使う（_auto_scope 参照）。
    used = set(chat.get("db_names") or [])
    for i in chat["render_log"]:
        if i.get("kind") == "sql" and i.get("sql"):
            used |= set(db.dbs_named_in(str(i["sql"])))
    chat["db_names"] = sorted(used)
    # 使った「表」も覚える（"DBファイル名.テーブル名"）。表ルーターで絞るとき、
    # この会話が実際に触った表は選から漏れても残すため（db_names の表版）。
    tabs = set(chat.get("table_names") or [])
    sqls = [str(i["sql"]) for i in chat["render_log"]
            if i.get("kind") == "sql" and i.get("sql")]
    if sqls:
        # db_names は「DB名.表名」と書かれたSQLでしか埋まらない。DBは1つなので
        # ふだんのSQLは修飾なしで、ここが常に空になり、表の記録が一度も残らなかった。
        # 実在するDBを直接見る（控えがあるので重くない）
        for f in db.list_db_files():
            try:
                prof = catalog.profile_db(f)
            except Exception as e:         # DBが消えた等。表の記録はあきらめてよい
                print(f"[chat] 使った表の記録を見送りました（{f.name}）: {e}")
                continue
            for t in prof["tables"].keys():
                pat = r"(?<!\w)" + re.escape(t) + r"(?!\w)"
                if any(re.search(pat, s, re.IGNORECASE) for s in sqls):
                    tabs.add(f"{f.name}.{t}")
    chat["table_names"] = sorted(tabs)
    saved = chats.save_chat(
        g.user, chat["id"], chat["messages"], chat["render_log"],
        db_names=chat["db_names"], tables={},
        table_names=chat.get("table_names") or [],
        title=chat.get("title") or "", created_at=chat.get("created_at") or "",
        # マイロボットの実行結果の印。続けて質問しても残す（読み込んだ会話に入っているので、そのまま渡る）
        robot=str(chat.get("robot") or ""))
    if saved.get("deleted"):
        # 処理の途中で（別のタブから）消された会話。書き戻されず、開いている会話にもしない
        if session.get("chat_id") == chat["id"]:
            session.pop("chat_id", None)
        return chat
    session["chat_id"] = chat["id"]
    chat["title"], chat["created_at"] = saved["title"], saved["created_at"]
    return chat


def _count_turns(render_log: list[dict]) -> int:
    """ユーザーの発言が何回あったか。"""
    return sum(1 for i in render_log
               if i.get("role") == "user" and i.get("kind") == "text")


def _split_at_turn(chat: dict, turn: int) -> tuple[list, list, str]:
    """指定の発言の直前までを切り出す。

    画面(render_log)とLLMの会話(messages)は別物なので、
    「何回目のユーザー発言か」を共通の目盛りにして両方を同じ位置で切る。
    戻り値は (切り詰めた messages, 切り詰めた render_log, もとの発言内容)。
    """
    seen, cut_log, original = 0, None, ""
    for i, item in enumerate(chat.get("render_log") or []):
        if item.get("role") == "user" and item.get("kind") == "text":
            if seen == turn:
                cut_log, original = i, item.get("content", "")
                break
            seen += 1
    if cut_log is None:
        raise ValueError(f"{turn + 1}番目の発言が見つかりません。")

    seen, cut_msg = 0, None
    for i, m in enumerate(chat.get("messages") or []):
        if m.get("role") == "user":
            if seen == turn:
                cut_msg = i
                break
            seen += 1
    if cut_msg is None:
        raise ValueError(f"{turn + 1}番目の発言が会話履歴にありません。")
    return chat["messages"][:cut_msg], chat["render_log"][:cut_log], original


def _web_log(render_log: list[dict], start: int = 0) -> list[dict]:
    """保存形式 → ブラウザ表示用。ファイルはダウンロードURLに差し替える。

    ユーザーの発言には通し番号(turn)を振る。巻き戻しのとき、
    画面のどの吹き出しが messages の何番目に当たるかを、これで対応付ける。
    """
    out = []
    turn = _count_turns(render_log[:start])
    for item in render_log[start:]:
        w = render_item_for_web(item)
        if item.get("role") == "user" and item.get("kind") == "text":
            w["turn"] = turn
            turn += 1
        # 中身(bytes)を持つアイテムは、種類を問わずダウンロードURLに置き換える
        if item.get("data"):
            token = _fs_put(item["data"], item.get("filename", "download"),
                                  item.get("mime", "application/octet-stream"),
                                  g.user.username)
            w["url"] = f"/api/file/{token}"
        if item.get("kind") == "sql":
            w["label"] = TOOL_LABELS.get(item.get("tool"), item.get("tool"))
        out.append(w)
    return out


def _history_rows(user) -> list[dict]:
    """サイドバーの「会話の履歴」に出す形。

    robot … マイロボットの実行結果の会話（「ロボットの実行結果を表示しない」で隠せる）
    keep  … マイロボットの元になった会話（自動では消えない。自分で消す前に、そのことを伝える）
    """
    items = chats.list_chats(user)
    kept = (chats._kept_for_robots(user) or set()) if items else set()
    return [{**c, "label": chats.label(c), "robot": chats.is_robot_run(c), "keep": c.get("id") in kept}
            for c in items]


@bp_chat.get("/api/history", endpoint="history")
@login_required
def chat_history():
    return jsonify({"chats": _history_rows(g.user),
                    "current": session.get("chat_id")})


@bp_chat.post("/api/chat/open")
@login_required
def open_chat():
    cid = _body().get("id")
    if not cid:
        session.pop("chat_id", None)
        return jsonify({"ok": True, "items": []})
    chat = chats.load_chat(g.user, cid)
    if chat is None:
        # ファイルが残っているのに読めない（途中で電源が落ちた・手で編集した等）ときは、
        # 「見つかりません」ではなく読めないことを伝える。履歴からは消えないので、
        # 何度も開こうとする人が「消せばよい」と分かるようにする
        if chats._chat_file(g.user, cid).exists():
            return jsonify({"error": "この会話のファイルが読めませんでした（壊れている可能性）。"
                                     "履歴からこの会話を削除してください。"
                                     "新しい会話は問題なく始められます。",
                            "broken": True}), 409
        return jsonify({"error": "この会話は見つかりませんでした。"}), 404
    session["chat_id"] = cid
    return jsonify({"ok": True, "items": _web_log(chat.get("render_log") or []),
                    "title": chat.get("title", "")})


@bp_chat.post("/api/chat/delete", endpoint="delete_chat")
@login_required
def _w_delete_chat():
    cid = _body().get("id")
    # 自分のフォルダの中しか見ないので、他人のIDを送っても他人のものは消えない。
    # そのとき deleted は false で返る（「消した」と言わない）
    deleted = chats.delete_chat(g.user, cid)
    if session.get("chat_id") == cid:
        session.pop("chat_id", None)
    return jsonify({"ok": True, "deleted": bool(deleted)})


# =============================================================================
# エージェントループ
# =============================================================================

def _msg_to_dict(m) -> dict:
    d = {"role": "assistant", "content": m.content}
    if m.tool_calls:
        d["tool_calls"] = [{"id": tc.id, "type": "function",
                            "function": {"name": tc.function.name,
                                         "arguments": tc.function.arguments}}
                           for tc in m.tool_calls]
    return d


def _extract_calls(m) -> list[dict]:
    if not m.tool_calls:
        return []
    return [{"id": tc.id, "name": tc.function.name, "arguments": tc.function.arguments}
            for tc in m.tool_calls]


def _call_previews(calls: list[dict], scope: list[dict], question: str) -> list[dict]:
    """実行『前』に見せる内容（生成SQLなど）。"""
    out = []
    for c in calls:
        try:
            args = json.loads(c["arguments"]) if c["arguments"] else {}
        except json.JSONDecodeError:
            args = {}
        custom = next((t for t in custom_tools.collect_everywhere(scope)
                       if t.get("name") == c["name"]), None)
        # 触れているテーブルを添える。画面ではカタログの該当テーブルへのリンクになり、
        # 「列の意味が分からない」と言われた場所から、そのまま説明を書きに行ける。
        if c["name"] in tools.SQL_TOOLS and "sql" in args:
            out.append({"role": "assistant", "kind": "sql", "tool": c["name"],
                        "call_id": c.get("id"),      # 失敗の項目から、このSQLの枠を辿るため
                        "sql": args["sql"], "purpose": args.get("purpose", ""),
                        "explanation": args.get("explanation", ""),
                        "question": question,
                        "tables": tables_in_sql(args["sql"], scope)})
        elif custom is not None:
            binds = ", ".join(f"{k}={v!r}" for k, v in args.items()) or "（引数なし）"
            sql = tools.render_sql(custom)
            out.append({"role": "assistant", "kind": "sql", "tool": c["name"],
                        "call_id": c.get("id"),
                        "sql": sql,
                        "purpose": f"{custom.get('description', '')[:60]} / 引数: {binds}",
                        # SQLは人が登録したものなので、AIの解説ではなく登録時の説明を出す
                        "explanation": custom.get("description", ""),
                        "question": question,
                        "tables": tables_in_sql(sql, scope)})
        elif c["name"] == "describe_table":
            # db は省略できる（DBは常に1つ）。省略時に "None." と出さない
            alias, table = args.get("db"), args.get("table")
            owner = (next((s for s in scope if s.get("alias") == alias), None)
                     if alias else (scope[0] if scope else None))
            out.append({"role": "assistant", "kind": "text",
                        "content": f"🛠 テーブル詳細を確認: `{table}`",
                        "tables": ([{"db": owner["name"], "table": table}]
                                   if owner and table else [])})
    return out


class _Guard:
    """同じ呼び出しを繰り返させないための見張り。

    LLMは、直せない指摘を受けると同じ引数のまま呼び直すことがある。
    そのまま通すと上限まで同じエラーが並び、ユーザーには何も残らない。
    2回目以降は実行せずに「同じ呼び出しです」と返し、
    それでも繰り返すならその質問を打ち切る。

    見張るのは失敗だけではない。**成功した呼び出しも覚えておく。**
    繰り返しやすいモデルは、正しい結果が返っていても同じ検索を何度も呼び、
    steps の上限まで使い切って回答を書かずに終わることがある
    （実測: 同じ文書検索を10回・103秒、毎回正解を得ていたのに無回答）。
    成功も覚えておけば、2回目は実行せず「結果はもう出ている」と差し戻せる。
    """

    LIMIT = 2                     # 同じ呼び出しが何回来たら打ち切るか

    def __init__(self):
        self.failed: dict[tuple, str] = {}    # 失敗した呼び出し -> 理由
        self.done: set[tuple] = set()         # 成功した呼び出し
        self.repeats = 0

    @staticmethod
    def key(call: dict) -> tuple:
        return (call["name"], (call.get("arguments") or "").strip())

    def seen(self, call: dict) -> bool:
        """同じ引数で実行済みか（成功・失敗どちらも）。実行前の判定に使う。"""
        k = self.key(call)
        return k in self.failed or k in self.done

    def note(self, call: dict, res: dict) -> None:
        k = self.key(call)
        if res.get("ok"):
            self.done.add(k)
            return
        try:
            why = json.loads(res["llm_content"]).get("error", "")
        except (ValueError, TypeError):
            why = ""
        self.failed[k] = why or "同じ内容で失敗しました。"

    def repeated(self, call: dict) -> str:
        """2回目以降の同じ呼び出しに返す、LLM向けの差し戻し文。

        前回が成功だったのか失敗だったのかで、言うべきことが違う。
        成功していたなら、直す必要はなく「もう答えを書ける」と伝える。
        """
        self.repeats += 1
        k = self.key(call)
        if k in self.done:
            return json.dumps({
                "error": "この呼び出しは既に実行済みです。もう一度は実行しません。",
                "hint": "前回の結果はこの会話の中に残っている。それを使って、"
                        "いま利用者への回答を書くこと。"
                        "同じツールを同じ引数で呼び直してはいけない。"
                        "本当に別の情報が要るなら、引数を変えて呼ぶこと。",
            }, ensure_ascii=False)
        return json.dumps({
            "error": "同じツールを同じ引数で呼び直しています。実行しませんでした。",
            "previous_error": self.failed.get(k, ""),
            "hint": "引数を直してから呼ぶこと。直せないなら、そのツールは諦めて"
                    "別の方法（表だけで示す・SQLを見直す・ユーザーに確認する）に切り替える。"
                    "同じ呼び出しをもう一度行ってはいけない。",
        }, ensure_ascii=False)

    @property
    def stuck(self) -> bool:
        return self.repeats >= self.LIMIT

    @property
    def stop_reason(self) -> str:
        """打ち切ったときに画面へ出す文言。失敗の連鎖か、堂々巡りかで変える。"""
        return _LOOP_MESSAGE if self.done and not self.failed else _STUCK_MESSAGE


def _stop_note(reason: str) -> dict:
    return {"role": "assistant", "kind": "text", "content": reason}


def _is_admin() -> bool:
    """管理者専用ツールを渡してよい相手か。

    「データ取り込み」画面が管理者専用なので、AI経由でも同じ線を引く。
    そうしないと、画面では見られない中身がチャットからは見える、という
    抜け道ができる。
    """
    return bool(getattr(g.get("user"), "is_admin", False))


#: カタログへの書き込みを断るときの文面（チャットのカードにそのまま出る）
_CATALOG_CONTRIB_DENIED = (
    "カタログ（用語集・例文）への登録は、管理者と、管理者が決めた人だけです。"
    "全員の回答に効く共有の設定のため、登録できる人を限っています。"
    "登録したい内容は管理者にお伝えください。")


def _may_contribute_catalog() -> bool:
    """チャットの登録カードからカタログを書き換えてよい相手か。

    カタログは全利用者のシステムプロンプトに毎回そのまま載り、AIには
    用語の定義に「必ず従う」・用語のSQL式を「そのまま使う」と指示している。
    つまりここを開けると、権限の低い利用者が管理者を含む全員の回答を
    左右できてしまう。既定は管理者と、管理者メニュー → 画面 の一覧にある人。
    env で従来の全員可に戻せる（そのときは一覧を見ない）。
    """
    return (config.CATALOG_OPEN_CONTRIB or _is_admin()
            or in_catalog_contrib(getattr(g.get("user"), "username", None)))


class _TurnClock:
    """1回の送信の所要時間の内訳。終わりにサーバのログへ1行出す（[turn]）。

    「考えています…」が長いとき、どこで待っているのかをログだけで切り分けるため:
      前処理（対象の決定・リアルタイム取り込み・プロンプトの組み立て）
      AIの往復ごとの「最初の応答まで」と「応答の終わりまで」
      道具（SQL・グラフ・文書検索…）の実行
    OpenAI が返す入力トークン数と「うちキャッシュが効いた分」も並べる。プロンプトの並び
    （brain.build_system_prompt）を変えた効果はこの数字で確かめる。カタログまでが全員で
    共通なら、2回目以降は入力の大半がキャッシュになるはず。
    """

    def __init__(self):
        self.t0 = time.perf_counter()
        self.pre = None                 # 前処理の秒数（_begin_turn の終わりで入る）
        self.rounds: list[dict] = []    # AIの往復ごとの記録
        self.model = ""
        self.reported = False

    def preprocessed(self) -> None:
        self.pre = time.perf_counter() - self.t0

    def round_started(self) -> None:
        self.rounds.append({"t0": time.perf_counter(), "first": None, "llm": None,
                            "tools": 0.0, "usage": None, "error": ""})

    def _cur(self) -> dict:
        if not self.rounds:
            self.round_started()
        return self.rounds[-1]

    def round_answered(self, msg) -> None:
        r = self._cur()
        r["llm"] = time.perf_counter() - r["t0"]
        r["first"] = getattr(msg, "first_at", None)
        r["usage"] = getattr(msg, "usage", None)

    def round_failed(self, e: Exception) -> None:
        r = self._cur()
        r["llm"] = time.perf_counter() - r["t0"]
        r["error"] = type(e).__name__

    def tool_time(self, seconds: float) -> None:
        self._cur()["tools"] += seconds

    def line(self, aborted: bool = False) -> str:
        total = time.perf_counter() - self.t0
        parts = []
        if self.pre is not None:
            parts.append(f"前処理 {self.pre:.1f}秒")
        for i, r in enumerate(self.rounds, 1):
            seg = [f"往復{i}:"]
            if r["error"]:
                seg.append(f"失敗（{r['error']}）{(r['llm'] or 0):.1f}秒")
            else:
                if r["first"] is not None:
                    seg.append(f"最初の応答まで {r['first']:.1f}秒")
                if r["llm"] is not None:
                    seg.append(f"AI {r['llm']:.1f}秒")
            if r["tools"]:
                seg.append(f"道具 {r['tools']:.1f}秒")
            u = r["usage"]
            if u:
                seg.append(f"入力 {u['input']:,}tok（うちキャッシュ {u['cached']:,}）"
                           f"出力 {u['output']:,}")
            parts.append(" ".join(seg))
        parts.append(f"合計 {total:.1f}秒" + ("（途中で切断）" if aborted else ""))
        return " / ".join(parts)

    def record(self, who: str, aborted: bool = False) -> dict:
        """ファイルに残す1行ぶん。秒は小数1桁、トークンは往復の合計（usage が無ければ null）。"""
        rs = self.rounds

        def tok(key):
            vals = [(r["usage"] or {}).get(key) for r in rs if r["usage"]]
            return sum(v for v in vals if isinstance(v, int)) if vals else None

        first = rs[0]["first"] if rs and rs[0]["first"] is not None else None
        return {"at": datetime.now().isoformat(timespec="seconds"), "user": who, "model": self.model or "",
                "pre": round(self.pre, 1) if self.pre is not None else None,
                "rounds": len(rs),
                "first": round(first, 1) if first is not None else None,
                "llm": round(sum(r["llm"] or 0.0 for r in rs), 1),
                "tools": round(sum(r["tools"] for r in rs), 1),
                "total": round(time.perf_counter() - self.t0, 1),
                "input": tok("input"), "cached": tok("cached"), "output": tok("output"),
                "ok": not any(r["error"] for r in rs), "aborted": bool(aborted)}

    def report(self, aborted: bool = False) -> None:
        if self.reported or (self.pre is None and not self.rounds):
            return
        self.reported = True
        try:
            who = g.user.username
        except Exception:
            who = "?"
        print(f"[turn] {who}（{self.model or '?'}）: {self.line(aborted)}")
        # 同じ内訳を月ごとのファイルにも残す（利用状況の「トークン」タブの「質問ごとの所要時間」が読む）
        try:
            llm.turn_log_add(self.record(who, aborted))
        except Exception as e:                   # 記録のために回答を止めない
            print(f"[turn] 記録できませんでした: {e}")


def _turn_clock() -> "_TurnClock":
    """この送信の _TurnClock（_begin_turn が g に置く）。無ければ新しく作る。"""
    try:
        clock = getattr(g, "turn_clock", None)
    except RuntimeError:                     # リクエストの外（検証など）
        return _TurnClock()
    if clock is None:
        clock = _TurnClock()
        g.turn_clock = clock
    return clock


def _advance(chat: dict, scope: list[dict], question: str) -> None:
    """最終回答が出るまで回す。

    実行するSQLは _call_previews で毎回チャットに出るので、
    何が走ったかは後からでも追える。
    """
    guard = _Guard()
    retried_empty = False
    clock = _turn_clock()
    for _ in range(config.MAX_AGENT_STEPS):
        clock.round_started()
        try:
            defs = tools.build_tools(scope, admin=_is_admin())
            model = models.current(g.user)
            clock.model = model
            # 文脈に収まらないぶんは、古い質問から落とした控えを送る
            # （chat["messages"] 自体は削らない。削ると巻き戻しの位置がずれる）
            msg = llm.chat(llm.history_for_llm(chat["messages"], model, defs),
                           defs, model=model)
        except Exception as e:
            clock.round_failed(e)
            chat["render_log"].append({"role": "assistant", "kind": "error",
                                       "message": _friendly_llm_error(e)})
            return
        clock.round_answered(msg)

        chat["messages"].append(_msg_to_dict(msg))
        if msg.content:
            chat["render_log"].append({"role": "assistant", "kind": "text",
                                       "content": msg.content})

        calls = _extract_calls(msg)
        if not calls:
            if (msg.content or "").strip():
                _note_if_cut(chat, msg)
                return                         # 最終回答
            # 本文もツール呼び出しも無い「空の最終回答」。そのまま受理すると
            # 画面には何も出ず、空のassistant発言が履歴に残って次の質問でも
            # 真似される（一度空になると、そのチャットがずっと無言になる）。
            # 履歴から取り除いて連鎖を断つ。空応答は散発的なことが多いので、
            # まずツール付きのままもう一度だけ聞き直し（ここで大抵は復帰する）、
            # それでも空ならツール無しで書き直させる。
            chat["messages"].pop()
            if not retried_empty:
                retried_empty = True
                continue
            if _append_final_answer(chat) is None:
                chat["render_log"].append(_stop_note(_EMPTY_MESSAGE))
            return

        fresh = [c for c in calls if not guard.seen(c)]
        chat["render_log"].extend(_call_previews(fresh, scope, question))
        t_tool = time.perf_counter()
        _execute(chat, calls, scope, guard)
        clock.tool_time(time.perf_counter() - t_tool)
        if guard.stuck:
            _append_final_answer(chat)
            chat["render_log"].append(_stop_note(guard.stop_reason))
            return

    _append_final_answer(chat)
    chat["render_log"].append(_stop_note(_LIMIT_MESSAGE))


_STUCK_MESSAGE = ("（同じ操作の失敗が続いたため、ここで止めました。"
                  "上のエラーに出ている列名や条件を指定し直すか、"
                  "質問を「まず集計だけ」「次にグラフ」のように分けて試してください。）")

_LOOP_MESSAGE = ("（同じ調べ物を繰り返していたため、ここで止めました。"
                 "必要なデータは上に出ています。）")

_LIMIT_MESSAGE = (f"（ツールの呼び出しが{config.MAX_AGENT_STEPS}回に達したので、"
                  "ここで一区切りにしました。続きが必要なら、"
                  "「続けて」と送るか、質問を分けてください。）")

def _friendly_llm_error(e: Exception) -> str:
    """LLM呼び出しの失敗を、利用者向けの言葉に整える。

    生の例外文をそのまま出すと、プロバイダのエラーJSONやGPUのメモリ事情まで
    画面に並び、利用者は自分のせいだと感じるか、意味が分からず不安になるだけ。
    よくある原因は言い換え、それ以外も詳細は短く切り詰めて添える。
    """
    s = str(e)
    low = s.lower()
    if "error parsing tool call" in low:
        return ("モデルの応答が途中で乱れたため、処理を続けられませんでした。"
                "もう一度送ってください（ローカルのモデルではまれに起きます）。")
    if "out of memory" in low or "cudamalloc" in low:
        return ("ローカルLLMのメモリが足りず、応答を作れませんでした。"
                "少し待ってからもう一度送ってください。")
    if "timed out" in low or "timeout" in low:
        return ("モデルの応答が時間内に返りませんでした。"
                "もう一度送るか、質問を短く分けてください。")
    # API の応答にある message だけを出す（生の例外文は JSON の飾りで160字が埋まり、
    # 肝心の「何をすればよいか」が切れていた）。管理者が原因を追えるよう少し長めに
    body = getattr(e, "body", None)
    detail = ""
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        detail = str((err or {}).get("message") or "")
    text = (detail or s)[:300]
    # API キーの断片（401 の文に末尾が入る）は伏せる。利用者が見ても直せず、管理者向けはログに出ている
    text = re.sub(r"sk-[A-Za-z0-9_*\-]{4,}", "sk-****", text)
    return f"LLM呼び出しに失敗しました: {text}"


_EMPTY_MESSAGE = ("（モデルから空の応答が返り、書き直しもできませんでした。"
                  "もう一度送ってみてください。繰り返すようなら、"
                  "新しい会話で質問し直してください。）")

_CUT_MESSAGE = ("（回答がモデルの出力上限で途中まででした。"
                "「続けて」と送ると続きを書きます。）")


def _note_if_cut(chat: dict, msg) -> dict | None:
    """出力が上限で切れていたら、その旨の注意書きを積んで返す。

    どのモデルにも出力上限はあり、達すると本文が文の途中で終わる。
    黙って出すと「完結した回答」に見えてしまうので、切れたことを画面に残す。
    """
    if getattr(msg, "finish_reason", None) != "length":
        return None
    item = _stop_note(_CUT_MESSAGE)
    chat["render_log"].append(item)
    return item


def _append_final_answer(chat: dict) -> dict | None:
    """ツールを渡さずに、最後にもう一度だけ回答を書かせる。

    打ち切りや上限で終わると、材料は揃っているのに回答が1行も無いまま
    終わることがあった（同じ検索を繰り返して steps を使い切る等）。
    ツールを渡さなければモデルは文章で答えるしかないので、
    そこまでに得た結果で締めさせる。ここで失敗しても黙って諦める
    （打ち切りの理由は、この後に別途表示される）。
    """
    try:
        msg = llm.chat(
            llm.history_for_llm(chat["messages"], models.current(g.user)) + [{
                "role": "user",
                "content": "ここまでの会話をふまえて、直前の質問に日本語で答えてください。"
                           "ツールは使えません。すでに得られた結果があれば、それだけを"
                           "根拠に簡潔に答えること。必要な情報が得られていない場合は、"
                           "憶測で埋めず「うまく処理できませんでした。もう一度質問して"
                           "ください」とだけ伝えること。内部の仕組み（ツール名・"
                           "データベースの構成・システムの状態）を説明してはいけない。",
            }], [], model=models.current(g.user),
            purpose="回答のまとめ")                   # [] ＝ ツールを渡さない
    except Exception as e:
        print(f"[chat] 最後の回答をまとめられませんでした: {e}")
        return None
    text = (getattr(msg, "content", "") or "").strip()
    if not text:
        return None
    chat["messages"].append(_msg_to_dict(msg))
    item = {"role": "assistant", "kind": "text", "content": text}
    chat["render_log"].append(item)
    return item


def _merge_alerts(content: str, alerts: list[dict]) -> str:
    """検算の不一致をツール結果に混ぜて、LLMに気づかせる。"""
    notes = [verify.llm_note(a) for a in alerts]
    try:
        data = json.loads(content)
        if isinstance(data, dict):
            data["verification_warnings"] = notes
            return json.dumps(data, ensure_ascii=False, default=str)
    except (ValueError, TypeError):
        pass
    return content + "\n\n【検算の不一致】" + json.dumps(notes, ensure_ascii=False, default=str)


def _fresh_alerts(chat: dict, alerts: list[dict]) -> list[dict]:
    """この会話でまだ見せていない検算だけを残す。

    同じデータ・同じルールの警告を質問のたびに繰り返すと、読まれなくなる。
    データが変わる（=キーの版が変わる）と、また1回だけ出る。
    """
    seen = {i.get("verify_key") for i in chat["render_log"] if i.get("verify_key")}
    return [a for a in alerts if a["key"] not in seen]


def _execute(chat: dict, calls: list[dict], scope: list[dict],
             guard: "_Guard | None" = None) -> None:
    for c in calls:
        if guard is not None and guard.seen(c):
            # 同じ呼び出しの繰り返し。実行せずに差し戻す（時間もお金も使わない）。
            # 前回が成功でも同じ。結果はもう会話に載っているので、
            # 取り直すのではなく、それを使って回答させる。
            chat["messages"].append({"role": "tool", "tool_call_id": c["id"],
                                     "content": guard.repeated(c)})
            continue
        res = tools.dispatch(c["name"], c["arguments"], scope, scope, admin=_is_admin())
        if guard is not None:
            guard.note(c, res)

        # 相互検証。数字が食い違っていたら、回答の前に画面とLLMの両方へ
        content = res["llm_content"]
        alerts = _fresh_alerts(chat, res.get("verify_alerts") or [])
        if alerts:
            content = _merge_alerts(content, alerts)
        chat["messages"].append({"role": "tool", "tool_call_id": c["id"],
                                 "content": content})
        if res.get("render"):
            item = dict(res["render"])
            if item.get("kind") == "error":
                # 画面はこれで「どのSQLの失敗か」を辿り、畳んであってもそのSQLの枠を開く。
                # 位置（最後に出たSQL）で推測すると、1回に複数のSQLが出たときに別の枠を開いてしまう。
                item["call_id"] = c["id"]
            chat["render_log"].append(item)
        for a in alerts:
            chat["render_log"].append(verify.render_item(a))


def _reply(chat: dict, before: int, replace: bool = False):
    _persist(chat)
    return jsonify({
        "ok": True,
        # replace=True のときは画面をいったん空にして全部描き直してもらう
        "items": _web_log(chat["render_log"], 0 if replace else before),
        "replace": replace,
        "chat_id": chat.get("id"),
        "title": chat.get("title", ""),
    })


class _TurnError(Exception):
    """送信を始められないときの理由。画面にそのまま出せる文言を持つ。"""

    def __init__(self, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.payload = {"error": message, **extra}
        self.status = status


@bp_chat.errorhandler(_TurnError)
def _turn_error(e: _TurnError):
    return jsonify(e.payload), e.status


def _auto_scope(question: str, chat: dict) -> list[dict]:
    """質問に合わせてAIへ渡すカタログの範囲を決める。利用者は何も選ばない。

    決め方は config.SCOPE_MODE:
      auto   … カタログ全体が「選択中モデルの読める量」に収まるならそのまま直載せ
               （ルーター省略＝選び漏れゼロ・プロンプトが毎回同一でキャッシュ最大）。
               収まらないときだけ表ルーターで絞り、詳細を保つ（既定）。
      router … 常に表ルーターで絞る。
      all    … 常に全部（収まらなければ要約モードに落ちる。旧来の挙動）。

    表で絞るときは、この会話で実際にSQLが触った表を残し続ける（「それをグラフに」の
    ような続き質問はルーターに手がかりが無いため）。判定できないときは絞らない＝
    要約モードに任せる。ルーターの不調で答えられなくなるのがいちばん悪い。

    サイドバーで利用者が外した表は、この一番外側で落とす。以降の判断
    （収まるか・ルーターに何を見せるか）を、外した後の姿で行うため。
    """
    scope = build_scope({f.name: [] for f in db.list_db_files()})
    off = set(rag.excluded_tables(g.user))
    if off:
        for s_ in scope:
            s_["tables"] = [t for t in s_["tables"] if t not in off]
        scope = [s_ for s_ in scope if s_["tables"]]
    if not scope:
        return scope
    if config.SCOPE_MODE == "all":
        return scope
    limit = models.inline_limit_for(models.current(g.user))
    if config.SCOPE_MODE == "auto" and catalog.inline_length(scope) <= limit:
        return scope                       # 全部入りで選び漏れゼロ
    chat_history = [i.get("content") or "" for i in (chat.get("render_log") or [])
               if i.get("role") == "user" and i.get("kind") == "text"]
    picked = llm.route_tables(question, scope, chat_history)
    if picked:
        # この会話で実際にSQLが触った表は選から漏れても残す（続き質問のため）。
        # ただし「いまもある表」に限る。消した・改名した表の名前をそのまま足すと、
        # その会話を開くたびに古い名前が復活し、AIに「（中身が読めません）」と
        # 書かれた表が渡り続ける
        now_tables = {s["name"]: set(s["tables"]) for s in scope}
        for t in (chat.get("table_names") or []):
            # 形式は "DBファイル名.テーブル名"。DBファイル名自体が .db を含むので
            # 最後のドットで割る（先頭で割ると equipment / db.stop_records になる）
            dbn, _, tn = str(t).rpartition(".")
            if tn and tn in now_tables.get(dbn, ()):
                picked.setdefault(dbn, [])
                if tn not in picked[dbn]:
                    picked[dbn] = sorted(set(picked[dbn]) | {tn})
        picked = llm.expand_tables_by_relations(picked, scope)
        for s in scope:
            sel = picked.get(s["name"])
            if sel and off:
                # ピン留め（過去にSQLが触った表）と関連の1ホップ補完は、
                # 利用者が外した表を知らない。ここで落とし直さないと、
                # 会話の続きで除外したはずの表が戻ってきてしまう
                sel = [t for t in sel if t not in off]
            if sel:
                s["tables"] = sel
    return scope


def _realtime_refresh(scope: list[dict]) -> None:
    """質問に入る前に、リアルタイム更新のテーブルを元ファイルに追随させる。

    取り込み直しの成否は履歴（kind=realtime）に残る。ここで失敗しても質問は
    止めない（読めなければ前回取り込んだ内容で答える、が決めごとのため）。
    """
    try:
        for r in jobs.refresh_realtime(scope):
            mark = "OK" if r.get("ok") else "NG"
            print(f"[realtime] {mark} {r.get('db_file')}/{r.get('table')}: "
                  f"{r.get('message')}")
    except Exception as e:
        # 表ごとの失敗は履歴に残るが、確認そのものが落ちたときは何も残らない。
        # ログだけだと誰も見ないので、取り込み履歴にも1行残す（画面の「取り込み」に出る）。
        # 回答は止めない（読めなければ前回取り込んだ内容で答える、が決めごと）
        print(f"[realtime] 更新の確認でエラー（回答は続行）: {e}")
        try:
            names = [s.get("name") or "" for s in (scope or [])]
            history.add_import_record(names[0] if names else "", "", False,
                                      f"取り込み直しの確認でエラー: {e}", kind="realtime")
        except Exception as e2:                # 履歴にも書けない。ログだけで諦める
            print(f"[realtime] 履歴にも残せませんでした: {e2}")


def _set_system_prompt(chat: dict, scope: list[dict]) -> None:
    """システムプロンプトを最新のカタログで作り直し、先頭（index 0）に差し替える。

    スコープが決まってから組む。ユーザー発言より後に組むが、置き場所は必ず先頭なので並び順は崩れない。
    """
    if not chat["messages"] or chat["messages"][0].get("role") != "system":
        chat["messages"].insert(0, {"role": "system", "content": ""})
    chat["messages"][0] = {"role": "system",
                           "content": llm.build_system_prompt(
                               scope, admin=_is_admin(),
                               model=models.current(g.user),
                               memory=memory_prompt(g.user))}


def _begin_turn(prepare: bool = True):
    """/send と /stream に共通する前処理。

    質問を検証し、スコープを確定し、会話にユーザーの発言を積むところまで。
    始められないときは _TurnError を投げる（呼び出し側で分岐を書かずに済む）。
    prepare=False（逐次表示）は、時間のかかる取り込み直しとプロンプトの組み立てを行わず、
    呼び出し側が応答を流し始めた後に _prepare_events で行う（進み具合を画面に出すため）。
    """
    g.turn_clock = _TurnClock()          # この送信の所要時間（終わりに [turn] で1行出す）
    body = _body()
    text = str(body.get("text") or "").strip()
    if not text:
        raise _TurnError("質問を入力してください。")
    if not llm.is_configured():
        raise _TurnError("LLMが未設定です。env の OPENAI_* を設定してください。")

    # ツールの実処理から、この利用者の検索対象と検索設定を引けるようにする。
    # dispatch は引数に利用者を持たないため、処理中のスレッドに置いて渡す。
    rag.set_current_user(g.user)
    # 同じ質問の中で同じSQLを2回実行しないための区切り。
    # ここで新しい質問だと宣言することで、前の質問の結果は使い回されなくなる
    # （データが入れ替わっていても古い数字を返す、という事故を防ぐ）。
    results.new_turn()

    chat = _load_current()
    was_new = not chat.get("id")          # この質問で会話ファイルができるのか（取り消すときに使う）

    images, show = _images_from(body.get("images"))
    if images and not models.is_vision(models.current(g.user)):
        raise _TurnError("いま選ばれているモデルは画像を扱えません。")

    # 質問は、重い処理（DBルーターのLLM呼び出し・リアルタイム取り込み）より
    # 先に保存する。保存が後ろだと、送信直後に別のチャットへ切り替えて戻った
    # とき（/api/chat/open は保存ファイルを読む）、質問がまだ無くて消えて見える。
    # ルーターはローカルLLMだと数十秒かかることがあり、その間ずっと消えたままになる。
    chat["messages"].append(llm.user_message(text, images))
    # 古い質問に付いた画像を注記へ差し替える。1枚で数MBの base64 が
    # 以後ずっと毎回送られるのを止める（画面の render_log には残る）。
    n_img = llm.drop_old_images(chat["messages"])
    if n_img:
        print(f"[chat] 古い画像 {n_img} 枚を履歴から外しました（{g.user.username}）")
    chat["render_log"].append({"role": "user", "kind": "text", "content": text,
                               "at": chats.now(),
                               **({"images": show} if show else {})})
    _persist(chat)

    try:
        scope = _auto_scope(text, chat)
        # DBが1つも無くても、ナレッジベースがあれば文書には答えられる。
        # 両方無いときだけ止める（この構成では何も調べようがないため）。
        if not scope and not rag.rag_available(g.user):
            raise _TurnError("いま調べられるものがありません。"
                             "サイドバーの SQLite3 か LightRAG で、"
                             "使うものにチェックを入れてください。")
        if prepare:
            _realtime_refresh(scope)
            _set_system_prompt(chat, scope)
            g.turn_clock.preprocessed()
    except _TurnError:
        # 始められなかったので、先に保存した質問を取り消す。
        # 残すと「答えの無い質問」が履歴に積まれ、次の質問でLLMにも送られる
        _undo_user_turn(chat, was_new)
        raise
    return chat, scope, text


def _undo_user_turn(chat: dict, was_new: bool) -> None:
    """積んだばかりのユーザー発言を、保存した分ごと取り消す。"""
    if chat["messages"] and chat["messages"][-1].get("role") == "user":
        chat["messages"].pop()
    if chat["render_log"] and chat["render_log"][-1].get("role") == "user":
        chat["render_log"].pop()
    if not chat.get("id"):
        return
    if was_new:
        # この質問で初めて出来た会話。空の会話を履歴に残さない
        chats.delete_chat(g.user, chat["id"])
        if session.get("chat_id") == chat["id"]:
            session.pop("chat_id", None)
        chat["id"] = None
    else:
        _persist(chat)


@bp_chat.post("/api/chat/send", endpoint="send")
@login_required
def _w_send():
    chat, scope, text = _begin_turn()
    before = len(chat["render_log"]) - 1
    _advance(chat, scope, text)
    _turn_clock().report()
    _schedule_memory(g.user, chat)
    return _reply(chat, before)


# =============================================================================
# ストリーミング送信
#
# 通常の /api/chat/send は、ツールを何回か呼んで最終回答が出るまで待ってから
# まとめて返す。待ち時間が長く、届いた瞬間に画面がいちばん下へ飛ぶ。
# こちらは、起きたことをその都度 Server-Sent Events で流す。
# =============================================================================

def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _prepare_events(chat: dict, scope: list[dict]):
    """逐次表示の前処理（取り込み直し → システムプロンプト）。進み具合を status で流す。

    まとめて返す経路の _begin_turn(prepare=True) と同じことを、応答を流し始めた後に行う。
    流し始めの前だと、ブラウザには何も伝えられず「考えています…」のまま固まって見える
    （スクレイピングの取り直しは最長5分）。
    """
    yield _sse("status", {"text": "取り込み直しが要るか確かめています…"})
    try:
        for kind, payload in jobs.iter_refresh_realtime(scope):
            if kind == "start":
                job, how = payload
                yield _sse("status", {"text": f"取り込み直しています: {job.get('table')}（{how}）…"})
            elif kind == "done":
                r = payload
                print(f"[realtime] {'OK' if r.get('ok') else 'NG'} {r.get('db_file')}/{r.get('table')}: "
                      f"{r.get('message')}")
    except Exception as e:
        # _realtime_refresh と同じ扱い: 回答は止めず、ログと取り込み履歴に残す
        print(f"[realtime] 更新の確認でエラー（回答は続行）: {e}")
        try:
            names = [s.get("name") or "" for s in (scope or [])]
            history.add_import_record(names[0] if names else "", "", False,
                                      f"取り込み直しの確認でエラー: {e}", kind="realtime")
        except Exception as e2:
            print(f"[realtime] 履歴にも残せませんでした: {e2}")
    yield _sse("status", {"text": "AI への説明（データカタログ）を組み立てています…"})
    _set_system_prompt(chat, scope)
    _turn_clock().preprocessed()


def _writing_label(name: str) -> str:
    """AI が道具の呼び出しを組み立てている間の表示（名前が届いてから引数が揃うまで）。"""
    if name == "run_sql_query":
        return "AI が SQL を書いています…"
    if name.startswith("plot_"):
        return "AI がグラフの指示を書いています…"
    if name == "search_knowledge_base":
        return "AI が検索の言葉を考えています…"
    if name.startswith("export_") or name == "build_report":
        return "AI がファイルの中身を書いています…"
    return f"AI が「{TOOL_LABELS.get(name, name)}」の指示を書いています…"


def _execute_with_status(chat: dict, call: dict, scope: list[dict], guard):
    """道具を別スレッドで実行し、終わるまで「いま何をしているか」（status）を流す。

    道具の中から brain.progress(text)（社内文書の検索の完了数など）が来たら、そのまま画面へ。
    作業スレッドにはリクエストの文脈（g.user）と、スレッドに置いてある利用者・出典番号・質問の
    区切りを写してから動かし、終わったら出典番号などを呼び元のスレッドに戻す
    （出典番号は1回の質問の中で通し番号なので、スレッドをまたいでも続きから振る）。
    失敗は呼び元で投げ直す（これまでと同じく generate() が画面に出す）。
    """
    from flask import current_app
    app_obj = current_app._get_current_object()
    user = g.user
    turn_id = results.current_turn()
    rag_state = rag.rag_thread_state()
    holder: dict = {"text": None, "state": None}
    err: list = []
    finished = threading.Event()

    def work():
        try:
            with app_obj.app_context():
                g.user = user
                rag.rag_thread_restore(rag_state)
                results.set_turn(turn_id)
                rag.set_progress(lambda t: holder.__setitem__("text", t))
                try:
                    _execute(chat, [call], scope, guard)
                finally:
                    holder["state"] = rag.rag_thread_state()
        except BaseException as e:              # 呼び元で投げ直す（ここで握りつぶさない）
            err.append(e)
        finally:
            finished.set()

    threading.Thread(target=work, daemon=True, name="aiagent-tool").start()
    last = None
    try:
        while not finished.wait(0.5):
            text = holder.get("text")
            if text and text != last:
                last = text
                yield _sse("status", {"text": text})
    except GeneratorExit:
        # 利用者が画面を閉じた。作業スレッドはまだ chat を書き換えているので、終わるまで待ってから
        # 抜ける（この後 generate() の finally が保存する。同期で動かしていた頃と同じ振る舞い）
        finished.wait()
        if holder.get("state"):
            rag.rag_thread_restore(holder["state"])
        raise
    if holder.get("state"):
        rag.rag_thread_restore(holder["state"])
    if err:
        raise err[0]


def _stream_advance(chat: dict, scope: list[dict], question: str):
    """_advance のストリーミング版。起きたことを逐次 yield する。"""
    guard = _Guard()
    retried_empty = False
    clock = _turn_clock()
    rounds = 0
    for _ in range(config.MAX_AGENT_STEPS):
        msg = None
        clock.round_started()
        rounds += 1
        yield _sse("status", {"text": f"AI に聞いています（{rounds}往復目）…"})
        try:
            defs = tools.build_tools(scope, admin=_is_admin())
            model = models.current(g.user)
            clock.model = model
            for kind, payload in llm.chat_stream(
                    llm.history_for_llm(chat["messages"], model, defs),
                    defs, model=model):
                if kind == "text":
                    yield _sse("delta", {"text": payload})
                elif kind == "tool":
                    # 道具の名前が分かった。引数が揃うまでの間、何を書いているかを出す
                    yield _sse("status", {"text": _writing_label(str(payload))})
                else:
                    msg = payload
        except Exception as e:
            clock.round_failed(e)
            item = {"role": "assistant", "kind": "error",
                    "message": _friendly_llm_error(e)}
            chat["render_log"].append(item)
            yield _sse("item", _web_log([item])[0])
            return
        clock.round_answered(msg)
        if msg is None:
            return

        chat["messages"].append(_msg_to_dict(msg))
        if msg.content:
            chat["render_log"].append({"role": "assistant", "kind": "text",
                                       "content": msg.content})
        calls = _extract_calls(msg)
        if not calls:
            yield _sse("text_end", {})
            if (msg.content or "").strip():
                cut = _note_if_cut(chat, msg)
                if cut:
                    yield _sse("item", _web_log([cut])[0])
                return                              # 最終回答
            # 空の最終回答（_advance 側の同名ブロックと同じ扱い）
            chat["messages"].pop()
            if not retried_empty:
                retried_empty = True
                continue           # まずツール付きのまま、もう一度だけ聞き直す
            answer = _append_final_answer(chat)
            if answer:
                yield _sse("item", _web_log([answer])[0])
            else:
                item = _stop_note(_EMPTY_MESSAGE)
                chat["render_log"].append(item)
                yield _sse("item", _web_log([item])[0])
            return

        yield _sse("text_end", {})
        fresh = [c for c in calls if not guard.seen(c)]
        previews = _call_previews(fresh, scope, question)
        chat["render_log"].extend(previews)
        for p in _web_log(previews):
            yield _sse("item", p)

        for c in calls:
            if guard.seen(c):
                _execute(chat, [c], scope, guard)      # 実行せず差し戻すだけ
                continue
            yield _sse("running", {"name": c["name"],
                                   "label": TOOL_LABELS.get(c["name"], c["name"])})
            before = len(chat["render_log"])
            t_tool = time.perf_counter()
            # 道具は別スレッドで動かし、待っている間は中からの進み具合（検索の完了数など）を画面へ
            yield from _execute_with_status(chat, c, scope, guard)
            clock.tool_time(time.perf_counter() - t_tool)
            for item in _web_log(chat["render_log"], before):
                yield _sse("item", item)

        if guard.stuck:
            answer = _append_final_answer(chat)
            if answer:
                yield _sse("item", _web_log([answer])[0])
            item = _stop_note(guard.stop_reason)
            chat["render_log"].append(item)
            yield _sse("item", _web_log([item])[0])
            return

    answer = _append_final_answer(chat)
    if answer:
        yield _sse("item", _web_log([answer])[0])
    item = _stop_note(_LIMIT_MESSAGE)
    chat["render_log"].append(item)
    yield _sse("item", _web_log([item])[0])


@bp_chat.post("/api/chat/stream")
@login_required
def stream():
    """1問1答をSSEで流す。イベントの種類:

        delta     … 回答の文字（少しずつ）
        text_end  … ひとまとまりの回答が終わった
        item      … 表・グラフ・ファイルなどの描画アイテム
        running   … ツールを実行し始めた
        status    … いま何をしているか（取り込み直し・AI に聞いている・道具の進み具合）
        end       … 終わり（保存後の会話ID・タイトルを載せる）
    """
    chat, scope, text = _begin_turn(prepare=False)   # 取り込み直しとプロンプトは流し始めの後で
    # 会話IDはここで確定させてセッションに入れる。
    # 応答を流し始めるとセッションに書けなくなるので、あとから入れても消える
    # （次の質問が別の会話として始まってしまう）。
    if not chat.get("id"):
        chat["id"] = chats.new_id()
        _hold_chat(chat["id"])       # 以後の書き戻しを直列にする
    session["chat_id"] = chat["id"]
    turn_id = results.current_turn()

    user = g.user
    # 会話の鍵は、応答を流し終えて保存するまで自分で持つ。Flask は「ビューが返った時点」で要求の後始末
    # （_release_chat）を一度通し、そのあとで応答を流す（stream_with_context は流し始めてから文脈を
    # 積み直す。Flask 3.1 で実測）。g に置いたままだと流す前に鍵が返り、同じ会話への別の送信（別タブ）が
    # 割り込んで、後から終わった方が先の分を丸ごと上書きしていた（点検 2026-11-03）
    held = [getattr(g, "_chat_lock", None)]
    g._chat_lock = None

    def release():
        """鍵を返す（何度呼ばれても1回だけ）。保存のあとに呼ぶ。"""
        lk, held[0] = held[0], None
        if lk is not None:
            try:
                lk.release()
            except RuntimeError:
                pass

    def generate():
        # 応答を流す処理が別のスレッドで回る構成でも設定を引けるようにする
        # （_begin_turn で入れたものは、そのスレッドには無い）。
        rag.set_current_user(user)
        results.set_turn(turn_id)
        # 利用者が画面を閉じた/更新したときは、次の書き込みで GeneratorExit が飛ぶ。
        # その場合も進んだところまでは保存するが、"end" はもう送れない
        # （切断後に yield すると RuntimeError になり、ログが汚れるだけ）。
        aborted = False
        try:
            yield from _prepare_events(chat, scope)
            yield from _stream_advance(chat, scope, text)
        except GeneratorExit:
            aborted = True
            raise
        except Exception as e:                       # 途中で落ちても接続は閉じる
            yield _sse("item", {"role": "assistant", "kind": "error",
                                "message": _friendly_llm_error(e)})
        finally:
            _turn_clock().report(aborted=aborted)
            _persist(chat)
            _schedule_memory(user, chat)         # パーソナライズの抜き出し（別スレッド。end は待たない）
            release()                            # 保存し終えたので、待っている送信に順番を渡す
            if not aborted:
                yield _sse("end", {"chat_id": chat.get("id"),
                                   "title": chat.get("title", "")})

    resp = Response(stream_with_context(generate()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})   # nginx等でのバッファ抑止
    # 1文字も流す前に応答が閉じられた（generate() が動かなかった）ときの保険。応答を閉じるときに必ず通る。
    # 動いたときは上で返し終えているので何もしない。放し忘れると、その会話は再起動まで送信できなくなる
    resp.call_on_close(release)
    return resp


@bp_chat.post("/api/chat/rewind")
@login_required
def rewind():
    """指定の発言まで巻き戻して、そこからやり直す。

    text を送ると、その発言を書き換えたうえで会話を続ける。
    text が空なら巻き戻すだけ（それ以降を消して、入力欄に戻す）。
    どちらも、その発言より後のやり取りは消える。
    """
    body = _body()
    try:
        turn = int(body.get("turn"))
    except (TypeError, ValueError):
        return jsonify({"error": "巻き戻す位置が指定されていません。"}), 400
    text = str(body.get("text") or "").strip()

    # 送信（_begin_turn）と同じ下ごしらえをここでもやる。どちらも
    # 処理中のスレッドに置いて渡す仕組みなので、書き直しだけ抜けていると
    #   ・そのスレッドを直前に使った別の利用者のナレッジベース設定で検索する
    #   ・前の質問で取った結果を使い回して、取り込み直す前の古い数字を返す
    # という、間違いに気づけない事故になる。
    rag.set_current_user(g.user)
    results.new_turn()
    g.turn_clock = _TurnClock()

    chat = _load_current()
    try:
        messages, render_log, original = _split_at_turn(chat, turn)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    dropped = len(chat["render_log"]) - len(render_log)
    chat["messages"], chat["render_log"] = messages, render_log

    if not text:
        _persist(chat)
        return jsonify({"ok": True, "replace": True,
                        "items": _web_log(chat["render_log"]),
                        "restored": original, "dropped": dropped,
                        "chat_id": chat.get("id"), "title": chat.get("title", "")})

    if not llm.is_configured():
        return jsonify({"error": "LLMが未設定です。env の OPENAI_* を設定してください。"}), 400
    scope = _auto_scope(text, chat)
    # 表を1つも選んでいなくても、文書（LightRAG）が選ばれていれば答えられる。
    # 送信のときと同じ規則にする（ここだけ厳しいと「書き直しだけ通らない」になる）
    if not scope and not rag.rag_available(g.user):
        return jsonify({"error": "いま調べられるものがありません。"
                                 "サイドバーの SQLite3 か LightRAG で、"
                                 "使うものにチェックを入れてください。"}), 400
    _realtime_refresh(scope)

    # やり直しなので、カタログの現状に合わせてシステムプロンプトも入れ直す
    if not chat["messages"] or chat["messages"][0].get("role") != "system":
        chat["messages"].insert(0, {"role": "system", "content": ""})
    chat["messages"][0] = {"role": "system",
                           "content": llm.build_system_prompt(
                               scope, admin=_is_admin(),
                               model=models.current(g.user),
                               memory=memory_prompt(g.user))}
    g.turn_clock.preprocessed()
    chat["messages"].append({"role": "user", "content": text})
    llm.drop_old_images(chat["messages"])     # 送信と同じ扱いにする
    chat["render_log"].append({"role": "user", "kind": "text", "content": text,
                               "at": chats.now()})

    _advance(chat, scope, text)
    _turn_clock().report()
    _schedule_memory(g.user, chat)
    return _reply(chat, 0, replace=True)


# =============================================================================
# メール送信
#
# 送信はここだけ。LLMは compose_email で下書きを作るところまでしかできず、
# 実際に外へ出るのはユーザーが画面の「送信」を押したときだけにしてある。
# 宛先の間違いは取り消せないため、AIの判断だけで外部に何かを出さない。
# =============================================================================

def _attachments_for(chat: dict, names: list) -> tuple[list, list]:
    """この会話で作ったファイルから、名前が一致する添付を集める。

    'all' が指定されたら直近に作ったものを全部付ける。
    戻り値は (添付, 見つからなかった名前)。
    """
    made = [i for i in (chat.get("render_log") or [])
            if i.get("kind") == "file" and i.get("data")]
    wanted = [str(n) for n in (names or [])]
    if not wanted:
        return [], []
    if any(w.lower() == "all" for w in wanted):
        picked = made[-5:]
        return [{"filename": i.get("filename"), "mime": i.get("mime"),
                 "data": i["data"]} for i in picked], []

    out, missing = [], []
    for w in wanted:
        hit = next((i for i in reversed(made)
                    if (i.get("filename") or "").lower() == w.lower()), None)
        if hit is None:                      # 部分一致でも拾う（拡張子の付け忘れなど）
            hit = next((i for i in reversed(made)
                        if w.lower() in (i.get("filename") or "").lower()), None)
        if hit is None:
            missing.append(w)
        else:
            out.append({"filename": hit.get("filename"), "mime": hit.get("mime"),
                        "data": hit["data"]})
    return out, missing


@bp_chat.post("/api/mail/send")
@login_required
def mail_send():
    """実際に送る。押したのがユーザー本人であることが唯一の前提。"""
    body = _body()
    draft = body.get("draft") or {}
    if not body.get("confirm"):
        return jsonify({"error": "確認されていません。"}), 400
    chat = _load_current()
    files, missing = _attachments_for(chat, draft.get("attach_filenames"))
    if missing:
        return jsonify({"error": f"添付ファイルが見つかりません: {', '.join(missing)}"}), 400
    # 本文に入れる送信者は、画面の値ではなく「押した本人」で確定させる
    draft["from_user"], draft["from_user_name"] = g.user.username, g.user.display_name
    try:
        record = mailer.send(draft, files, user=g.user.username)
    except mailer.MailError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"送信に失敗しました: {e}"}), 500

    chat["render_log"].append({
        "role": "assistant", "kind": "text",
        "content": ("📤 " + record["message"]
                    + f"（件名: {record['subject']} / 宛先: {', '.join(record['to'])}"
                    + (f" / 添付: {', '.join(record['attachments'])}"
                       if record["attachments"] else "") + "）")})
    _persist(chat)
    return jsonify({"ok": True, "record": record})


@bp_chat.post("/api/mail/test")
@admin_required
def mail_test():
    """SMTPの疎通確認だけ（メールは送らない）。"""
    return jsonify(mailer.test_connection())


@bp_chat.post("/api/chat/glossary-save")
@login_required
def glossary_save():
    """チャットの登録カードから、用語をカタログの用語集へ保存する。

    AIは propose_glossary_term でカードを出すところまで。書き込みはこの
    エンドポイントだけで、カードのボタンを押したときに起こる。
    誰がいつ何を変えたかは catalog_history に必ず残す。

    既定では管理者と、管理者メニュー → 画面 の一覧にある人（_may_contribute_catalog）。
    用語集は全利用者のシステムプロンプトに載り、AIには
    「必ずその定義に従う」と指示しているため、ここを開けると権限の低い利用者が
    全員の回答を左右できる。皆で育てる運用に戻すなら CATALOG_OPEN_CONTRIB。
    """
    if not _may_contribute_catalog():
        return jsonify({"error": _CATALOG_CONTRIB_DENIED}), 403
    body = _body()
    term = str(body.get("term") or "").strip()
    desc = str(body.get("description") or "").strip()
    sql = str(body.get("sql") or "").strip()
    table = str(body.get("table") or "").strip()
    if not term or not desc:
        return jsonify({"error": "用語と説明が必要です。"}), 400
    try:
        path = db.path_for(body.get("db") or "")
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 400
    # 表に紐づける用語は、その表が今もあるときだけ受ける（消した表の用語だけが残らないように）
    if table and table not in catalog.profile_db(path)["tables"]:
        return jsonify({"error": f"「{table}」は見つかりませんでした。"
                                 "消された・名前が変わった可能性があります。画面を読み直してください。"}), 400

    meta = catalog.load_meta_for_edit(path)
    entry = {"description": desc, "sql": sql}
    gl = catalog.table_glossary(meta, table) if table else catalog.db_glossary(meta)
    old = gl.get(term)
    if catalog.is_locked(old):
        # 管理者が確定（ロック）した用語は、チャットからは上書きできない
        return jsonify({"error": f"「{term}」は確定済み（ロック中）の用語です。"
                                 "変更が必要なら、管理者がデータカタログでロックを解除してから行います。"}), 403
    gl[term] = entry                                     # 既存の用語を消さずに足す
    if table:
        catalog.set_table_glossary(meta, table, gl)
    else:
        meta["glossary"] = gl
    catalog.save_meta(path, meta)
    catalog_history.add_catalog_change("glossary", "update" if old else "add", path.name, term,
                        user=g.user.username, table=table or None,
                        before=old, after=entry, source="chat")
    where = table if table else "全体"
    return jsonify({"ok": True,
                    "message": f"「{term}」を {where} の用語集に"
                               f"{'上書き登録' if old else '登録'}しました。"
                               "次の質問からAIがこの定義に従います。"})


@bp_chat.post("/api/chat/save-example")
@login_required
def save_example():
    """チャットの登録カードから、例文をカタログへ保存する。

    誰がいつ何を変えたかは catalog_history に必ず残す。同じSQLの例文が既にあれば、
    質問文と説明を更新する。既定では管理者と一覧の人だけ（glossary_save と同じ理由。
    例文もシステムプロンプトに「正しいと確認済みの例」として載るため）。
    """
    if not _may_contribute_catalog():
        return jsonify({"error": _CATALOG_CONTRIB_DENIED}), 403
    scope = build_scope({f.name: [] for f in db.list_db_files()})
    body = _body()
    q = str(body.get("question") or "").strip()
    sql = str(body.get("sql") or "").strip()
    desc = str(body.get("description") or "").strip()
    if not q or not sql:
        return jsonify({"error": "質問とSQLの両方が必要です。"}), 400

    # 例文はDBごとのファイルに残すので、保存先を1つに決める必要がある。
    # 複数のDBを選んでいても、SQLがどのDBを見ているかで決められる。
    # DBをまたぐ例文（人事の勤怠 × マスタの社員、など）は珍しくないため、
    # 「1つだけ選んでいるとき」に限ると保存できる場面が狭くなりすぎる。
    hits = dbs_in_sql(sql, scope)
    # 登録カード（propose_example）は置き場のDBを持っている。あればそれを使う。
    # SQLに DB名 が無い（単一DBの略記など）ときも、カードの db で決められる。
    asked = str(body.get("db") or "").strip()
    target = next((s for s in scope if s["name"] == asked or s.get("alias") == asked), None) if asked else None
    if target is None:
        target = hits[0] if hits else (scope[0] if len(scope) == 1 else None)
    if target is None:
        return jsonify({"error": "このSQLがどのデータの例文か判断できませんでした。"
                                 "db を指定してください。"}), 400

    p = Path(target["path"])
    meta = catalog.load_meta_for_edit(p)
    examples = meta.get("examples") or []

    # 同じSQLが既にあれば、増やさずにその1件の質問文・説明を更新する。
    # 例文は毎回プロンプトに載るので、言い回し違いで同じSQLが並ぶと
    # トークンを食うだけで精度は上がらない。
    same = catalog.find_example(examples, sql)
    if catalog.is_locked(same):
        return jsonify({"error": "この例文は確定済み（ロック中）です。"
                                 "変更が必要なら、管理者がデータカタログでロックを解除してから行います。"}), 403
    if same is not None:
        before = dict(same)
        same["q"] = q
        if desc:
            same["description"] = desc
        meta["examples"] = catalog.dedupe_examples(examples)
        catalog.save_meta(p, meta)
        catalog_history.add_catalog_change("example", "update", p.name, q,
                            user=g.user.username, before=before,
                            after={k: same.get(k) for k in ("q", "description", "sql")},
                            source="chat")
        return jsonify({"ok": True, "added": False, "updated": True,
                        "message": f"同じSQLの例文があったため、"
                                   f"質問文を「{q}」に更新しました。"})
    if len(examples) >= catalog.EXAMPLES_MAX:
        return jsonify({"error": f"例文は{catalog.EXAMPLES_MAX}件までです。"
                                 "データカタログの「質問とSQLの例文」で古いものを"
                                 "整理してください。"}), 400

    new_entry = {"q": q, "sql": sql}
    if desc:
        new_entry["description"] = desc
    meta["examples"] = catalog.dedupe_examples([*examples, new_entry])
    catalog.save_meta(p, meta)
    catalog_history.add_catalog_change("example", "add", p.name, q, user=g.user.username,
                        after=new_entry, source="chat")
    return jsonify({"ok": True, "added": True, "message": "例文に追加しました。"})


# =============================================================================
# マイロボット
#
# 利用者ごとに「気に入った処理の流れ」へ名前を付けて保存し、AIなしで再現する。
#
# 会話には、AIが実際に呼んだ道具（名前＋引数）とその結果が順に残っている。
# それを抜き出して「手順」として保存し、あとで同じ順に tools.dispatch で呼び直す。
# AIは介在しないので、数字は毎回同じになり、LLMの費用も待ち時間もかからない。
#
#   ・置き場は data/users/<利用者>/robots.json（本人だけ。会話と同じ扱い）
#   ・実行は新しい会話の中で行い、表・グラフ・ファイルはいつもどおり並ぶ。
#     会話には道具の呼び出しと結果も積むので、そのあと「これをグラフに」と続けられる
#   ・「実行日で変わる値」＝引数の中の日付らしい値（SQLの文字列・数値の年、ファイル名、
#     メールの件名・本文）に「先月／今月／前日…」の扱いを付け、実行日から計算して差し込む口。
#     引数の中では {{d1}} のような印で持つ（holes に kind="date" で定義）。
#     昔の「穴」（実行のたびに聞く {{h1}}）は画面から無くしたが、保存済みのものは登録時の値で動く
#   ・道具は実行する本人の権限で呼ぶ（管理者限定の道具は一般利用者では止まる）。
#     SQLは会話と同じ SELECT 専用ガードを通る
#   ・手順同士の受け渡し（result_id）は、実行のたびに新しい id へ付け替える
# =============================================================================

#: 手順に入れない道具。調べ物（AIが列を知るためのもの）と、人が確定するカタログ登録
_ROBOT_SKIP_TOOLS = {"describe_table", "propose_glossary_term", "propose_example"}
ROBOT_NAME_MAX = 60
#: 管理者が決める値（管理者メニュー → マイロボット）。画面・API・env のどこから来ても、この範囲に収める
ROBOT_SETTING_RANGES = {"max_per_user": (1, 200), "min_interval_hours": (0, 720), "max_steps": (1, 100),
                        "workers": (1, 16)}
ROBOT_SETTING_LABELS = {"max_per_user": "1人あたりの登録上限数",
                        "min_interval_hours": "定期実行の最短の間隔（時間）",
                        "max_steps": "1つのロボットの手順数の上限",
                        "workers": "同時に動かす数"}
#: 「いま試す」の連打を止める間隔（分）。試運転は管理者の最低間隔の対象外で、次回の予定も動かさない
ROBOT_TRY_GAP_MINUTES = 3
#: メールの本文の末尾に付ける結果の表の行数。それより多いぶんは添付を見てもらう
ROBOT_MAIL_TABLE_ROWS = 20
_ROBOT_SQL_STR = re.compile(r"'((?:[^']|'')*)'")
_ROBOT_SQL_IDENT = re.compile(r'"(?:[^"]|"")*"')          # 二重引用符の識別子（列名など）
# 数値は半角だけ（\d は全角の１２３にも当たり、SQLに埋めると列名扱いになる）
_ROBOT_SQL_NUM = re.compile(r"(?<![\w.'\"])-?[0-9]+(?:\.[0-9]+)?(?![\w.'\"])")
_ROBOT_HOLE = re.compile(r"\{\{([hd]\d+)\}\}")     # h=昔の「穴」 d=実行日で変わる値
_ROBOT_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
#: robots.json の「読む → 差し替える → 書き戻す」を直列にする。無いと2つのタブから
#: 同時に保存したとき（実行の終わりに last_run を書くのも保存）、後勝ちで片方が消える
_robots_lock = threading.RLock()
#: いま実行中のロボット {(利用者名, id)}。別のタブから同時に押されても、同じ手順を二重に走らせない
_robots_running: set = set()
_ROBOTS_BROKEN = ("マイロボットの保存ファイル（robots.json）が読めません。壊れている可能性が"
                  "あるため、上書きせずに止めました。管理者に連絡してください。")


class RobotConflict(ValueError):
    """同じ名前・同じ内容のマイロボットがすでにある（画面には 409 で返す）。"""


def _robot_setting_defaults() -> dict:
    return {"max_per_user": config.ROBOT_MAX_PER_USER,
            "min_interval_hours": config.ROBOT_MIN_INTERVAL_HOURS,
            "max_steps": config.ROBOT_MAX_STEPS,
            "workers": config.ROBOT_WORKERS}


def _robot_clamp(key: str, value):
    """範囲に収めて、件数・手順数は整数に、間隔は小数2桁の数にする。数でなければ ValueError。"""
    lo, hi = ROBOT_SETTING_RANGES[key]
    v = float(str(value).strip())
    if v != v:                                   # NaN
        raise ValueError(key)
    v = max(lo, min(v, hi))
    return round(v, 2) if key == "min_interval_hours" else int(v)


def robot_settings() -> dict:
    """マイロボットの決めごと。管理者が画面で保存した値 > env（config） > 既定。

    範囲の外・数でない値が入っていても落とさず、範囲に寄せる／既定に戻す。
    """
    out = dict(_robot_setting_defaults())
    p = config.ROBOT_SETTINGS_FILE
    if p.exists():
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except Exception as e:
            print(f"[robot] 決めごとの設定を読めませんでした: {p} ({e})")
            data = {}
        if isinstance(data, dict):
            for k in out:
                if k in data:
                    out[k] = data[k]
    for k in list(out):
        try:
            out[k] = _robot_clamp(k, out[k])
        except (TypeError, ValueError):
            out[k] = _robot_clamp(k, _robot_setting_defaults()[k])
    return out


def robot_settings_note() -> dict:
    """誰がいつ保存したか（画面の添え書き用）。保存されていなければ空。"""
    p = config.ROBOT_SETTINGS_FILE
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    return ({"updated_by": str(data.get("updated_by") or ""),
             "updated_at": str(data.get("updated_at") or "")}
            if isinstance(data, dict) else {})


def save_robot_settings(values: dict, user: str | None = None) -> dict:
    """管理者が決めた値を保存する。範囲の外・数でないものは ValueError（保存しない）。"""
    with _settings_file_lock:           # 読む→直す→書くを1本にする
        return _save_robot_settings_locked(values, user)


def _save_robot_settings_locked(values: dict, user: str | None = None) -> dict:
    cur = robot_settings()
    for k in ROBOT_SETTING_RANGES:
        if k not in values:
            continue
        try:
            v = float(str(values[k]).strip())
        except (TypeError, ValueError):
            raise ValueError(f"「{ROBOT_SETTING_LABELS[k]}」は数で入力してください。")
        lo, hi = ROBOT_SETTING_RANGES[k]
        if not (lo <= v <= hi):
            raise ValueError(f"「{ROBOT_SETTING_LABELS[k]}」は {lo}〜{hi} の範囲で入力してください。")
        cur[k] = _robot_clamp(k, v)
    p = config.ROBOT_SETTINGS_FILE
    config.write_text_atomic(p, yaml.safe_dump({**cur, "updated_by": user or "", "updated_at": chats.now()},
                                               allow_unicode=True, sort_keys=False))
    return robot_settings()


def _hours_label(hours) -> str:
    h = float(hours)
    if h == int(h):
        return f"{int(h)} 時間"
    m = round(h * 60)
    return f"{m} 分" if m < 60 else f"{h:g} 時間"


def _robot_fingerprint(robot: dict) -> str:
    """手順の中身の指紋。名前が違っても、同じ道具を同じ引数で同じ順に呼ぶなら同じ値になる。

    手順同士の受け渡し（result_id）は会話ごとに番号が違う（r_3 と r_7）ので、
    「何番目の手順の何番目の結果か」に置き換えてから比べる。AIの解説文（explanation）は
    会話ごとに言い回しが変わるだけなので見ない。
    """
    ids: dict = {}
    steps = robot.get("steps") or []
    for i, s in enumerate(steps):
        for rid in _as_ids(s.get("produced")):
            ids.setdefault(rid, f"#{i}.{len(ids)}")

    def walk(v):
        if isinstance(v, str):
            return ids.get(v, v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items() if k != "explanation"}
        return v

    # 同じ印でも「先月」と「今月」は別の手順なので、日付の扱いも指紋に入れる
    dates = [[h.get("key"), h.get("mode")] for h in (robot.get("holes") or []) if h.get("kind") == "date"]
    return json.dumps([[s.get("name"), walk(s.get("arguments") or {})] for s in steps] + dates,
                      ensure_ascii=False, sort_keys=True)


def _robot_check_dup(robot: dict, others: list[dict], content: bool = True) -> None:
    """同じ名前（content=True なら同じ内容も）のものがあれば RobotConflict。others は自分以外。"""
    name = str(robot.get("name") or "").strip()
    if any(str(r.get("name") or "").strip() == name for r in others):
        raise RobotConflict(f"同じ名前のマイロボット「{name}」がすでにあります。別の名前にしてください。")
    if not content:
        return
    fp = _robot_fingerprint(robot)
    same = next((r for r in others if _robot_fingerprint(r) == fp), None)
    if same is not None:
        raise RobotConflict(f"同じ内容のマイロボット「{same.get('name')}」がすでにあります"
                            "（同じ道具を同じ順・同じ値で呼ぶ手順です）。そちらを実行してください。")


def _robot_try_wait(robot: dict):
    """「いま試す」を次に押せる時刻（datetime）。いま押してよければ None。

    試運転は管理者の最低間隔（定期実行の間隔）の対象外。ただし連打だけは数分止める
    （同じ手順が続けて走って、ファイルやメールが二重になるのを防ぐ）。
    """
    from datetime import timedelta
    last = None
    for h in reversed([h for h in (robot.get("history") or []) if isinstance(h, dict)]):
        if h.get("source") == "manual":
            last = parse_dt(h.get("at"))
            break
    if last is None:
        return None
    nxt = last + timedelta(minutes=ROBOT_TRY_GAP_MINUTES)
    return nxt if nxt > datetime.now() else None


def _robots_path(user) -> Path:
    key = getattr(user, "safe_key", None) or str(user)
    return config.USER_META_DIR / key / "robots.json"


def _robots_raw(user) -> tuple[dict, bool]:
    """(ファイルの中身 {"robots": [...], "last_ok": {...}}, 壊れているか)。

    壊れているときに黙って空を返すと、次の保存で「新しい1件だけ」に上書きされて
    残りが全部消える。読めないことを呼び元に伝え、書く側はそこで止める。
    last_ok は「同じ内容の前回うまくいった実行」の台帳（指紋 → 時刻）。ロボットを消して
    作り直しても「前回の実行」が消えないように、ロボットとは別に持つ（いまは表示に使うだけ。
    「いま試す」の連打止めは実行履歴から数える）。
    """
    p = _robots_path(user)
    if user is None or not p.exists():
        return {"robots": []}, False
    data = _read_json(p)
    if not isinstance(data, dict) or not isinstance(data.get("robots"), list):
        return {"robots": []}, True
    return data, False


def _robots_read(user) -> tuple[list[dict], bool]:
    """(ロボットの一覧, ファイルが壊れているか)。"""
    data, broken = _robots_raw(user)
    return [r for r in data["robots"] if isinstance(r, dict) and r.get("id")], broken


def _robots_ledger(data: dict) -> dict:
    ledger = data.get("last_ok")
    return dict(ledger) if isinstance(ledger, dict) else {}


def _robots_write(user, items: list[dict], ledger: dict) -> None:
    """robots.json を書く。台帳は古いもの（31日より前）を落として持ち回る。"""
    from datetime import timedelta
    keep: dict = {}
    floor = datetime.now() - timedelta(days=31)
    for fp, at in ledger.items():
        try:
            if datetime.fromisoformat(str(at)) >= floor:
                keep[str(fp)] = str(at)
        except ValueError:
            continue
    _write_json(_robots_path(user), {"robots": items, "last_ok": keep})


def robots_list(user) -> list[dict]:
    return _robots_read(user)[0]


def robot_get(user, rid: str) -> dict | None:
    return next((r for r in robots_list(user) if r.get("id") == rid), None)


def robot_save(user, robot: dict, check_dup=None, touch: bool = True) -> dict:
    """保存して、保存した形を返す。id が無ければ新規。

    check_dup … True なら同じ名前・同じ内容のものがあれば断る（RobotConflict）。"name" なら名前だけ見る
                （改名。中身が同じロボットが昔から2つあっても、名前は変えられるように）。
                省略時は新規のときだけ True。実行結果（last_run）の書き戻しでは見ない。
    """
    with _robots_lock:
        robot = dict(robot)
        data, broken = _robots_raw(user)
        if broken:
            raise ValueError(_ROBOTS_BROKEN)
        items = [r for r in data["robots"] if isinstance(r, dict) and r.get("id")]
        ledger = _robots_ledger(data)
        fp = _robot_fingerprint(robot)
        if check_dup is None:
            check_dup = not robot.get("id")
        if check_dup:
            _robot_check_dup(robot, [r for r in items if r.get("id") != robot.get("id")],
                             content=(check_dup != "name"))
        if not robot.get("id"):
            limit = robot_settings()["max_per_user"]
            if len(items) >= limit:
                raise ValueError(f"マイロボットは1人 {limit} 件までです。使わないものを削除してください"
                                 "（上限は管理者が決めています）。")
            robot["id"] = chats.new_id()
            robot["created_at"] = chats.now()
            # 消して作り直しても間隔はリセットされない: 同じ内容の前回の実行を台帳から引き継ぐ
            if not robot.get("last_run") and ledger.get(fp):
                robot["last_run"], robot["last_status"] = ledger[fp], "ok"
                robot["last_message"] = "（同じ内容のマイロボットの前回の実行）"
        # 「更新」は人が直したときだけ動かす。実行の書き戻しでも動かすと、
        # 画面の「作成・更新」が実行時刻と同じ意味になり、いつ直したのか分からなくなる
        if touch:
            robot["updated_at"] = chats.now()
        if robot.get("last_status") == "ok" and robot.get("last_run"):
            ledger[fp] = max(str(ledger.get(fp) or ""), str(robot["last_run"]))
        items = [r for r in items if r.get("id") != robot["id"]] + [robot]
        items.sort(key=lambda r: r.get("created_at") or "")
        _robots_write(user, items, ledger)
        return robot


def robot_delete(user, rid: str) -> bool:
    with _robots_lock:
        data, broken = _robots_raw(user)
        if broken:
            raise ValueError(_ROBOTS_BROKEN)
        items = [r for r in data["robots"] if isinstance(r, dict) and r.get("id")]
        left = [r for r in items if r.get("id") != rid]
        if len(left) == len(items):
            return False
        _robots_write(user, left, _robots_ledger(data))   # 台帳は残す（消して作り直す抜け道を塞ぐ）
        return True


def _robot_result_ids(data) -> list[str]:
    """道具の結果に含まれる result_id を、出てくる順に集める。

    SQL実行はトップレベルに1つ持つが、分析系（ABC分析・予測など）は
    tables[].result_id のように入れ子で持つ。どちらも次の手順が指すので、全部拾う。
    """
    out: list[str] = []

    def walk(v):
        if isinstance(v, dict):
            rid = v.get("result_id")
            if isinstance(rid, str) and rid and rid not in out:
                out.append(rid)
            for k, x in v.items():
                if k != "result_id":
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(data)
    return out


def _as_ids(produced) -> list[str]:
    """古い保存（文字列1つ）と新しい保存（一覧）の両方を一覧として扱う。"""
    if isinstance(produced, str):
        return [produced] if produced else []
    return [p for p in (produced or []) if isinstance(p, str) and p]


def _robot_sqls(args) -> list[str]:
    """引数の中の SQL を全部集める（export_excel の sheets[].sql のような入れ子も）。"""
    out: list[str] = []

    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                if k == "sql" and isinstance(x, str) and x.strip():
                    out.append(x)
                else:
                    walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(args)
    return out


def _robot_steps_from_chat(chat: dict) -> list[dict]:
    """会話から「AIが呼んだ道具」を順に抜き出す。失敗した呼び出しは入れない。

    戻り値: [{"turn": 何回目の質問か(0始まり), "question", "name", "arguments": dict,
              "produced": その呼び出しが返した result_id | None}]
    """
    msgs = [m for m in (chat.get("messages") or []) if isinstance(m, dict)]
    out, turn, question = [], -1, ""
    for idx, m in enumerate(msgs):
        role = m.get("role")
        if role == "user":
            turn += 1
            c = m.get("content")
            question = c if isinstance(c, str) else next(
                (p.get("text", "") for p in (c or [])
                 if isinstance(p, dict) and p.get("type") == "text"), "")
            continue
        if role != "assistant" or not m.get("tool_calls"):
            continue
        # 結果は、この発言の直後に並ぶ tool メッセージから id で引く。会話全体の
        # 辞書にしないのは、互換サーバが同じ id を使い回すことがあるため
        follow: dict = {}
        for m2 in msgs[idx + 1:]:
            if m2.get("role") != "tool":
                break
            follow.setdefault(str(m2.get("tool_call_id")), m2.get("content") or "")
        for tc in m["tool_calls"]:
            fn = (tc or {}).get("function") or {}
            name = str(fn.get("name") or "")
            if not name or name in _ROBOT_SKIP_TOOLS:
                continue
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(args, dict):
                continue
            content = follow.get(str(tc.get("id")))
            if content is None:
                continue                       # 結果が無い（途中で切れた呼び出し）
            try:
                data = json.loads(content)
            except (ValueError, TypeError):
                data = None                    # 文章で返す道具（結果は成功扱い）
            if isinstance(data, dict) and data.get("error"):
                continue                       # 失敗・差し戻し（同じ呼び出しの繰り返し）
            out.append({"turn": turn, "question": question, "name": name, "arguments": args,
                        "produced": _robot_result_ids(data)})
    return out


def _robot_candidates(steps: list[dict]) -> list[dict]:
    """穴にできる値。SQLは文字列リテラルと数値、それ以外の引数は値そのもの。

    id は「手順:引数:開始:終了」。保存のときに同じ抜き出しをやり直して突き合わせる。
    """
    out = []
    ids = {rid for s in steps for rid in _as_ids(s.get("produced"))}
    for i, s in enumerate(steps):
        for key, val in (s.get("arguments") or {}).items():
            if key in ("result_id", "explanation", "purpose"):
                continue
            if isinstance(val, str) and val in ids:
                continue                       # 前の手順の結果を指す印。穴にはしない
            if key == "sql" and isinstance(val, str):
                # 文字列リテラルの中身。'' は SQL の書き方なので、見せる値は ' に戻す
                spans = [(m.start(1), m.end(1), "text", m.group(1).replace("''", "'"))
                         for m in _ROBOT_SQL_STR.finditer(val)]
                skip = [(a, b) for a, b, _, _ in spans]
                # "2024" のような二重引用符の中は列名なので、数値の候補から外す
                skip += [(m.start(), m.end()) for m in _ROBOT_SQL_IDENT.finditer(val)]
                for m in _ROBOT_SQL_NUM.finditer(val):
                    if any(a <= m.start() < b for a, b in skip):
                        continue
                    spans.append((m.start(), m.end(), "number", m.group(0)))
                for a, b, kind, text in sorted(spans):
                    if text.strip():
                        out.append({"id": f"{i}:{key}:{a}:{b}", "step": i, "arg": key,
                                    "kind": kind, "value": text})
            elif isinstance(val, str) and val.strip() and len(val) <= 200:
                out.append({"id": f"{i}:{key}:0:{len(val)}", "step": i, "arg": key,
                            "kind": "text", "value": val})
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                out.append({"id": f"{i}:{key}:0:0", "step": i, "arg": key,
                            "kind": "number", "value": str(val)})
    return out


def _robot_apply_holes(steps: list[dict], chosen: list[dict]) -> list[dict]:
    """選ばれた値を {{hN}} に置き換える（steps はその場で書き換える）。穴の定義を返す。

    chosen は {"ids": [候補の id…], "label"}（あとで変えられる値。2026-11-21 から）か、昔の {"id", "label"}。
    あとで変えられる値の文字は、条件ではない所の同じ文字（件名・題名・SELECT の 'EQ-A01' など）もいっしょに置き換える。
    """
    if not chosen:
        return []
    cands = {c["id"]: c for c in _robot_candidates(steps)}
    cands.update({c["id"]: c for c in _robot_value_candidates(steps)})
    holes, picks, taken = [], [], set()
    scope = None
    for n, ch in enumerate(chosen, 1):
        ch = ch or {}
        ids = [str(x) for x in (ch.get("ids") if isinstance(ch.get("ids"), list) else [ch.get("id")]) if x]
        cs = [cands.get(x) for x in ids]
        if not ids or any(c is None for c in cs):
            raise ValueError("あとで変える値が見つかりません（会話が変わった可能性）。作り直してください。")
        first = cs[0]
        label = str(ch.get("label") or "").strip() or first.get("label") or f"値{n}"
        key = f"h{n}"
        hole = {"key": key, "label": label[:40], "kind": first["kind"], "sample": first["value"]}
        if isinstance(ch.get("ids"), list):
            hole["edit"] = True                 # カードで変えられる値（あとで変えられる値の欄に出す）
            for k in ("int", "min", "unit", "column", "op"):
                if first.get(k) not in (None, "", False):
                    hole[k] = first[k]
            if first["kind"] == "text" and first.get("column"):
                if scope is None:
                    scope = build_scope({f.name: [] for f in db.list_db_files()})
                sql = (steps[first["step"]].get("arguments") or {}).get("sql")
                table = _robot_value_meta(first, tables_in_sql(sql, scope, limit=50) if isinstance(sql, str) else [])[1]
                if table:
                    hole["table"] = table       # 入力の候補（その列に入っている値）を引くため
        holes.append(hole)
        for c in cs:
            a, b = (int(x) for x in c["id"].split(":")[-2:])     # 昔の候補は位置を id にだけ持つ
            picks.append((c["step"], c["arg"], a, b, key))
            taken.add(c["id"])
        if hole.get("edit") and _robot_spreadable(first):
            for sp in _robot_spread_spans(steps, first["value"], taken):
                picks.append((*sp, key))
                taken.add(f"{sp[0]}:{sp[1]}:{sp[2]}:{sp[3]}")
    # 同じ引数の中では後ろから置き換える（前を置き換えると位置がずれる）。重なる所は飛ばす
    picks.sort(key=lambda t: (t[0], str(t[1]), -t[2]))
    right: dict = {}
    for step_i, arg, a, b, key in picks:
        if (step_i, arg) in right and b > right[(step_i, arg)]:
            continue
        val = steps[step_i]["arguments"][arg]
        token = "{{" + key + "}}"
        steps[step_i]["arguments"][arg] = (val[:a] + token + val[b:]) if isinstance(val, str) else token
        right[(step_i, arg)] = a
    return holes


# --- あとで変えられる値（2026-11-21） ---------------------------------------------------
# 条件の中の数値や名前（装置・担当者・しきい値・上位の件数・さかのぼる日数）に「あとで変える」の印を付けると、
# 値を {{hN}} の印にし、いまの値を穴（hole["value"]）に持つ。マイロボットのカードでいつでも書き換えられ、
# 手動・定期のどちらの実行もいまの値で動く（作り直し不要）。昔の「穴」（聞く型）と同じ仕組みに乗せる。

#: 値の直前が「比べる記号・LIKE・GLOB」
_ROBOT_CMP_OP = re.compile(r"(?is)(==|=|<>|!=|<=|>=|<|>|\bNOT\s+LIKE|\bLIKE|\bNOT\s+GLOB|\bGLOB)\s*\Z")
_ROBOT_LIMIT_TAIL = re.compile(r"(?i)\bLIMIT\s*\Z")
_ROBOT_BETWEEN_TAIL = re.compile(r"(?is)\bBETWEEN\s*\Z|\bBETWEEN\s+(?:'(?:[^']|'')*'|[-\w.]+)\s+AND\s*\Z")
#: 比べる相手の列名（別名つき・"…"・`…`・[…] も）
_ROBOT_COL_TAIL = re.compile(r'(?:[^\s()=<>!,\'"`\[\].]+\.)?("(?:[^"]|"")+"|`[^`]+`|\[[^\]]+\]|[^\s()=<>!,\'"`\[\].]+)\s*\Z')
#: SQLite の日付の修飾（'-44 days' など）。数だけを変えられる値にする
_ROBOT_DATE_MOD = re.compile(r"(?i)^\s*([+-]?)\s*([0-9]+)\s*(day|month|year|hour|minute)s?\s*$")
_ROBOT_MOD_UNITS = {"day": ("日数", "日"), "month": ("月数", "か月"), "year": ("年数", "年"),
                    "hour": ("時間", "時間"), "minute": ("分", "分")}


def _robot_col_before(text: str) -> str:
    """比べる記号の左の列名（別名と引用符を外す）。式（SUM(x) など）なら式のまま。分からなければ空。"""
    t = text.rstrip()
    if t.endswith(")"):
        depth, i = 0, len(t) - 1
        while i >= 0:
            if t[i] == ")":
                depth += 1
            elif t[i] == "(":
                depth -= 1
                if depth == 0:
                    break
            i -= 1
        if i < 0:
            return ""
        m = re.search(r"([A-Za-z_]\w*)\s*\Z", t[:i])
        return ((m.group(1) if m else "") + t[i:])[:40]
    m = _ROBOT_COL_TAIL.search(t)
    if not m:
        return ""
    name = m.group(1)
    if name[:1] in '"`[':
        name = name[1:-1].replace('""', '"')
    return "" if name.upper() in ("WHERE", "AND", "OR", "NOT", "ON", "HAVING", "WHEN", "THEN", "ELSE", "SELECT") else name


def _robot_cond_of(sql: str, a: int) -> dict | None:
    """SQL の a の位置で始まる値（文字列なら開きの '）が、条件の値なら {op, column}。そうでなければ None。

    条件の値 = 比べる相手（= < > LIKE など）・IN (…) の中・BETWEEN の両端・LIMIT の件数。
    SELECT の列や関数の引数（strftime('%Y', …)・'start of month'）は条件ではないので拾わない。
    """
    left = sql[:a].rstrip()
    if _ROBOT_LIMIT_TAIL.search(left):
        return {"op": "LIMIT", "column": ""}
    m = _ROBOT_CMP_OP.search(left)
    if m:
        return {"op": re.sub(r"\s+", " ", m.group(1).upper()), "column": _robot_col_before(left[:m.start()])}
    if _ROBOT_BETWEEN_TAIL.search(left):
        k = list(re.finditer(r"(?is)\bBETWEEN\b", left))
        return {"op": "BETWEEN", "column": _robot_col_before(left[:k[-1].start()]) if k else ""}
    if left.endswith("(") or left.endswith(","):
        # IN ( の中か。閉じていない開きかっこまで戻って、その前が IN（NOT IN）かを見る
        depth, i = 0, len(left) - 1
        while i >= 0:
            if left[i] == ")":
                depth += 1
            elif left[i] == "(":
                if depth == 0:
                    break
                depth -= 1
            i -= 1
        if i >= 0:
            before = left[:i].rstrip()
            mi = re.search(r"(?is)\bIN\s*\Z", before)
            if mi:
                # NOT IN は除く条件（いま当たる値の見出しを変え、0件の確認はしない）。2026-11-22 まで IN と同じに扱っていた
                head = before[:mi.start()].rstrip()
                neg = re.search(r"(?is)\bNOT\s*\Z", head)
                col_text = head[:neg.start()].rstrip() if neg else head
                return {"op": "NOT IN" if neg else "IN", "column": _robot_col_before(col_text)}
    return None


def _robot_vcand(i: int, arg: str, text: str, a: int, b: int, kind: str, value: str, op: str = "",
                 column: str = "", unit: str = "", int_: bool = False, min_=None, label: str = "") -> dict:
    """あとで変えられる値の候補1つ。id は _robot_candidates と同じ「手順:引数:開始:終了」。"""
    return {"id": f"{i}:{arg}:{a}:{b}", "step": i, "arg": arg, "a": a, "b": b, "kind": kind, "value": value,
            "op": op, "column": column, "unit": unit, "int": int_, "min": min_, "label": label,
            "place": f"手順{i + 1} {_ROBOT_PLACE_NAMES.get(arg, arg)}",
            "before": _robot_ctx(text[max(0, a - _ROBOT_CTX):a], a > _ROBOT_CTX, left=True),
            "after": _robot_ctx(text[b:b + _ROBOT_CTX], b + _ROBOT_CTX < len(text), left=False)}


def _robot_sql_value_cands(i: int, sql: str) -> list[dict]:
    """1つの SQL の中の、あとで変えられる値の候補。日付らしい値（実行日で変わる値の側）は除く。"""
    dates = [(a, b) for a, b, *_ in _robot_dates_in_text(sql, sql=True)]

    def is_date(a, b):
        return any(not (b <= da or a >= db_) for da, db_ in dates)

    out = []
    strs = list(_ROBOT_SQL_STR.finditer(sql))
    for m in strs:
        a, b, content = m.start(1), m.end(1), m.group(1)
        mm = _ROBOT_DATE_MOD.match(content)
        if mm:                                   # date(今日, '-44 days') の 44（さかのぼる日数）
            unit = mm.group(3).lower()
            out.append(_robot_vcand(i, "sql", sql, a + mm.start(2), a + mm.end(2), "number", mm.group(2),
                                    op="MOD", unit=unit, int_=True, min_=0,
                                    label=("さかのぼる" if mm.group(1) == "-" else "ずらす") + _ROBOT_MOD_UNITS[unit][0]))
            continue
        if not content.strip() or is_date(a, b):
            continue
        cond = _robot_cond_of(sql, m.start())
        if not cond:
            continue
        va, vb = a, b
        if cond["op"] in ("LIKE", "NOT LIKE", "GLOB", "NOT GLOB"):
            inner = content.strip("%*")          # LIKE の % は外し、中の言葉だけを変える
            if not inner:
                continue
            va = a + (len(content) - len(content.lstrip("%*")))
            vb = va + len(inner)
        out.append(_robot_vcand(i, "sql", sql, va, vb, "text", sql[va:vb].replace("''", "'"),
                                op=cond["op"], column=cond["column"]))
    skip = [(m.start(), m.end()) for m in strs]
    skip += [(m.start(), m.end()) for m in _ROBOT_SQL_IDENT.finditer(sql)]
    skip += [(m.start(), m.end()) for m in _ROBOT_SQL_IDENT2.finditer(sql)]
    for m in _ROBOT_SQL_NUM.finditer(sql):
        if any(x <= m.start() < y for x, y in skip) or is_date(m.start(), m.end()):
            continue
        cond = _robot_cond_of(sql, m.start())
        if not cond:
            continue
        lim = cond["op"] == "LIMIT"
        out.append(_robot_vcand(i, "sql", sql, m.start(), m.end(), "number", m.group(0), op=cond["op"],
                                column=cond["column"], int_=lim, min_=1 if lim else None,
                                label="上位の件数" if lim else ""))
    return out


def _robot_value_candidates(steps: list[dict]) -> list[dict]:
    """あとで変えられる値の候補（条件の値・LIMIT・日付の修飾の数・ユーザー定義ツールの引数）。

    id は _robot_candidates と同じ「手順:引数:開始:終了」で、保存のときに同じ抜き出しをやり直して突き合わせる。
    """
    try:
        custom = {t.get("name"): t for t in custom_tools.collect_everywhere(include_disabled=True)}
    except Exception:
        custom = {}
    ids = {rid for s in steps for rid in _as_ids(s.get("produced"))}
    out = []
    for i, s in enumerate(steps):
        args = s.get("arguments") or {}
        if isinstance(args.get("sql"), str):
            out.extend(_robot_sql_value_cands(i, args["sql"]))
        tool = custom.get(s.get("name"))
        if not tool:
            continue
        params = {str(p.get("name") or ""): p for p in (tool.get("parameters") or []) if isinstance(p, dict)}
        for key, val in args.items():
            if key not in params or key == "sql" or isinstance(val, bool):
                continue
            label = str(params[key].get("description") or key).strip()[:24]
            if isinstance(val, (int, float)):
                out.append(_robot_vcand(i, key, "", 0, 0, "number", str(val), op="ARG", label=label))
            elif (isinstance(val, str) and val.strip() and len(val) <= 200 and val not in ids
                  and not _robot_dates_in_text(val)):
                kind = "number" if str(params[key].get("type")) in ("integer", "number") else "text"
                out.append(_robot_vcand(i, key, val, 0, len(val), kind, val, op="ARG", label=label))
    return out


def _robot_spreadable(c: dict) -> bool:
    """同じ文字の件名・題名などもいっしょに変えてよい値か（2文字以上の文字。数だけの値は他の数と取り違える）。"""
    v = str(c.get("value") or "")
    return c.get("kind") == "text" and len(v) >= 2 and not re.fullmatch(r"[0-9.,+\-]+", v)


def _robot_spread_spans(steps: list[dict], value: str, taken: set) -> list[tuple]:
    """条件ではない所にある同じ文字（いっしょに変わる場所）。(手順, 引数, 開始, 終了) の並び。

    SQL は文字列の中身がその値と同じもの（SELECT 'EQ-A01' AS 装置 など）、それ以外の引数（件名・本文・題名・
    ファイル名…）は部分一致。前の手順の結果を指す印・AIの解説・宛先は見ない。
    """
    out = []
    for i, s in enumerate(steps):
        for key, val in (s.get("arguments") or {}).items():
            if not isinstance(val, str) or key in _ROBOT_DATE_SKIP_KEYS:
                continue
            if key == "sql":
                for m in _ROBOT_SQL_STR.finditer(val):
                    if (m.group(1).replace("''", "'") == value
                            and f"{i}:sql:{m.start(1)}:{m.end(1)}" not in taken):
                        out.append((i, "sql", m.start(1), m.end(1)))
                continue
            start = 0
            while True:
                k = val.find(value, start)
                if k < 0:
                    break
                if f"{i}:{key}:{k}:{k + len(value)}" not in taken:
                    out.append((i, key, k, k + len(value)))
                start = k + len(value)
    return out


def _robot_value_meta(c: dict, tables: list[dict]) -> tuple:
    """(名前の初期値, 表, 入力の候補)。名前は列の説明（データカタログ）の頭、無ければ列名。候補はその列に入っている値。"""
    label, table, choices = c.get("label") or "", "", []
    col = c.get("column") or ""
    if col and "(" not in col:
        for t in tables:
            try:
                path = db.path_for(t["db"])
                prof_t = (catalog.profile_db(path).get("tables") or {}).get(t["table"]) or {}
                meta_cols = ((catalog.load_meta(path).get("tables") or {}).get(t["table"]) or {}).get("columns") or {}
            except Exception:
                continue
            names = {cc.get("name") for cc in (prof_t.get("columns") or []) if isinstance(cc, dict)}
            if col not in names and col not in meta_cols:
                continue
            table = t["table"]
            desc = str((meta_cols.get(col) or {}).get("description") or "").strip()
            if not label and desc:
                label = re.split(r"[（(：:、。]", desc)[0].strip()[:24]
            if c.get("kind") == "text" and c.get("op") not in ("LIKE", "NOT LIKE", "GLOB", "NOT GLOB"):
                vals = ((prof_t.get("col_stats") or {}).get(col) or {}).get("values") or []
                choices = [str(v[0]) for v in vals if isinstance(v, (list, tuple)) and v and v[0] is not None][:50]
            break
    return (label or col or "値")[:40], table, choices


def _robot_value_title(c: dict) -> str:
    """登録画面の1行の見出し（EQ-A01（equip_code）／上位 10 件／44 日（さかのぼる日数））。"""
    v = c["value"]
    if c.get("op") == "LIMIT":
        return f"上位 {v} 件"
    if c.get("op") == "MOD":
        return f"{v} {_ROBOT_MOD_UNITS[c['unit']][1]}（{c.get('label')}）"
    col = c.get("column")
    return f"{v}（{col}）" if col else v


def _robot_value_groups(steps: list[dict]) -> list[dict]:
    """登録画面の「あとで変えられる値」。同じ値（数は同じ列の同じ値）をまとめて1行にし、名前の初期値（列の説明）・
    場所（前後の文つき）・いっしょに変わる場所（同じ文字の件名など）・入力の候補（列に入っている値）を添える。"""
    cands = _robot_value_candidates(steps)
    if not cands:
        return []
    scope = build_scope({f.name: [] for f in db.list_db_files()})
    tables_of: dict = {}
    groups: dict = {}
    for c in cands:
        key = ("text:" + c["value"] if c["kind"] == "text"
               else f"number:{c['value']}:{c['op']}:{c['column']}:{c['unit']}:{c['arg'] if c['op'] == 'ARG' else ''}")
        g = groups.get(key)
        if g is None:
            if c["step"] not in tables_of:
                sql = (steps[c["step"]].get("arguments") or {}).get("sql")
                tables_of[c["step"]] = tables_in_sql(sql, scope, limit=50) if isinstance(sql, str) else []
            label, table, choices = _robot_value_meta(c, tables_of[c["step"]])
            g = groups[key] = {"key": key, "kind": c["kind"], "value": c["value"], "label": label,
                               "title": _robot_value_title(c), "ids": [], "where": [], "int": c["int"],
                               "min": c["min"], "unit": c["unit"], "column": c["column"], "table": table,
                               "choices": choices, "spread": _robot_spreadable(c)}
        g["ids"].append(c["id"])
        g["where"].append({"place": c["place"], "step": c["step"], "question": str(steps[c["step"]].get("question") or "")[:80],
                           "value": c["value"], "before": c["before"], "after": c["after"]})
    for g in groups.values():
        if g.pop("spread"):
            for i, arg, a, b in _robot_spread_spans(steps, g["value"], set(g["ids"])):
                text = steps[i]["arguments"][arg]
                g["where"].append({"place": f"手順{i + 1} {_ROBOT_PLACE_NAMES.get(arg, arg)}", "step": i,
                                   "question": str(steps[i].get("question") or "")[:80], "value": g["value"], "spread": True,
                                   "before": _robot_ctx(text[max(0, a - _ROBOT_CTX):a], a > _ROBOT_CTX, left=True),
                                   "after": _robot_ctx(text[b:b + _ROBOT_CTX], b + _ROBOT_CTX < len(text), left=False)})
    return list(groups.values())


def _robot_check_value(h: dict, value) -> str:
    """あとで変えられる値（昔の穴も）の入力を確かめて整える。おかしければ ValueError（画面にそのまま出す）。"""
    v = str(value if value is not None else "").strip()
    label = h.get("label") or h.get("key")
    if not v:
        raise ValueError(f"「{label}」の値を入れてください。")
    if len(v) > 200:
        raise ValueError(f"「{label}」は200文字以内にしてください。")
    if h.get("kind") == "number":
        v = unicodedata.normalize("NFKC", v)       # 全角の１２３を半角に
        if not _ROBOT_NUMBER.fullmatch(v):
            raise ValueError(f"「{label}」は数値で入力してください（入力: {v}）。")
        if h.get("int") and not re.fullmatch(r"[0-9]+", v):
            raise ValueError(f"「{label}」は 0 以上の整数で入力してください（入力: {v}）。")
        if h.get("min") is not None and float(v) < float(h["min"]):
            raise ValueError(f"「{label}」は {h['min']} 以上にしてください（入力: {v}）。")
    return v


#: 一致のしかた（「=」の条件の文字の値だけ。完全に一致のほかは、実行のときだけ LIKE に書き換える）。
#: カードで選べるのは完全に一致・含む・で始まる・で終わる。pattern（打った % と _ を記号として使う）は
#: 2026-11-22 に選べなくした（記号は利用者に通じなかった）。前に選んだロボットはそのまま動く
ROBOT_MATCHES = {"exact": "完全に一致", "contains": "含む", "prefix": "で始まる", "suffix": "で終わる",
                 "pattern": "記号で指定"}
_ROBOT_LIKE_MATCHES = ("contains", "prefix", "suffix", "pattern")
_ROBOT_EQ_OPS = ("=", "==", "<>", "!=")
_ROBOT_LIKE_OPS = ("LIKE", "NOT LIKE", "GLOB", "NOT GLOB")
#: 除く条件（当たった値を外す）。カードのいま当たる値は「いま除かれる値」と出し、0件の確認はしない
_ROBOT_NEG_OPS = ("<>", "!=", "NOT IN", "NOT LIKE", "NOT GLOB")
#: いま当たる値を出せる条件（_robot_match_cond が形を知っているもの）
_ROBOT_PREVIEW_OPS = _ROBOT_EQ_OPS + ("IN", "NOT IN") + _ROBOT_LIKE_OPS
#: 実行のときだけ使う印。{{hN:like}} は「含む」などにした値を LIKE の中へ差し込む所
_ROBOT_HOLE_FILL = re.compile(r"\{\{([hd]\d+)(:like)?\}\}")


def _robot_like_escape(v: str) -> str:
    """LIKE の中で、%・_・バックスラッシュを文字どおりに扱わせる（ESCAPE のバックスラッシュと組で使う）。"""
    return v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _robot_like_value(match: str | None, v: str) -> str:
    """一致のしかたに合わせた LIKE の言葉（ESCAPE のバックスラッシュと組で使う）。打った % と _ は文字どおり。

    含む＝前後に %、で始まる＝後ろに %、で終わる＝前に %。記号で指定（pattern。前に選んだもの）だけは打ったまま。
    """
    if match == "pattern":
        return v
    e = _robot_like_escape(v)
    return {"prefix": e + "%", "suffix": "%" + e}.get(match or "", "%" + e + "%")


def _robot_sql_to_like(sql: str, holes: list[dict]) -> str:
    """完全に一致でない値の条件（= '{{hN}}'）を LIKE に書き換える。実行のときだけで、保存した手順は変えない。

    <> と != は NOT LIKE に。<= や >= は書き換えない（前の文字を見て除く）。
    """
    for h in holes:
        if (h.get("kind") != "text" or h.get("match") not in _ROBOT_LIKE_MATCHES
                or h.get("op") not in _ROBOT_EQ_OPS):
            continue
        key = h["key"]
        sql = re.sub(r"(?<![<>!=])(==|=|<>|!=)(\s*)'\{\{" + re.escape(key) + r"\}\}'",
                     lambda m: (("NOT LIKE" if m.group(1) in ("<>", "!=") else "LIKE") + m.group(2)
                                + "'{{" + key + ":like}}' ESCAPE '\\'"), sql)
    return sql


def _robot_value_scope() -> list[dict]:
    """あとで変えられる値を確かめる・探すときに読む表（マイロボットの実行と同じく全部の表）。"""
    return build_scope({f.name: [] for f in db.list_db_files()})


def _robot_like_shape(robot: dict, key: str) -> tuple[str, str]:
    """LIKE・GLOB の言葉の前後にある記号（'%山田%' なら ('%', '%')、'EQ-%' なら ('', '%')）。

    保存した手順の SQL の LIKE（GLOB）の直後から読む（いっしょに変わる所の '{{hN}}' は見ない）。見つからなければ前後とも %。
    """
    pat = re.compile(r"(?is)\b(?:LIKE|GLOB)\s*'([%*]*)\{\{" + re.escape(key) + r"\}\}([%*]*)'")
    for s in robot.get("steps") or []:
        sql = (s.get("arguments") or {}).get("sql") if isinstance(s, dict) else None
        m = pat.search(sql) if isinstance(sql, str) else None
        if m:
            return m.group(1), m.group(2)
    return "%", "%"


def _robot_shape_match(shape: tuple) -> str:
    """LIKE の言葉の前後の記号を、一致のしかたの名前に（カードの「入れた文字を含むものを探します」）。"""
    pre, post = shape
    return "contains" if pre and post else "suffix" if pre else "prefix" if post else "exact"


def _robot_match_cond(h: dict, value: str, match: str | None = None,
                      shape: tuple = ("%", "%")) -> tuple[str, str] | None:
    """入れた値が当たる条件（WHERE 列 ◯◯ の ◯◯）と、バインドする値。除く条件（<>・NOT IN・NOT LIKE）も当たる側を返す。

    match を渡せば、まだ保存していない一致のしかたで見る（カードのいま当たる値）。shape は LIKE・GLOB の言葉の前後の記号。
    形の分からない条件（> や BETWEEN など）は None。
    """
    op = h.get("op")
    if op in _ROBOT_EQ_OPS:
        m = match or h.get("match") or "exact"
        if m in _ROBOT_LIKE_MATCHES:
            return "LIKE :v ESCAPE '\\'", _robot_like_value(m, value)
        return "= :v", value
    if op in ("IN", "NOT IN"):
        return "= :v", value
    if op in ("LIKE", "NOT LIKE"):
        return "LIKE :v", shape[0] + value + shape[1]
    if op in ("GLOB", "NOT GLOB"):
        return "GLOB :v", shape[0] + value + shape[1]
    return None


def _robot_value_hits(h: dict, value: str, shape: tuple = ("%", "%")) -> int | None:
    """文字の値が、いまのデータに当たるか（0＝1件も無い、1＝ある）。確かめられない値は None。

    当てる条件（=・IN・LIKE・GLOB と、含むなどにしたもの）だけを見る。除く条件（<>・NOT IN・NOT LIKE）は
    0件でも困らないので見ない。shape は LIKE・GLOB の言葉の前後の記号（_robot_like_shape）。
    """
    if (h.get("kind") != "text" or not h.get("table") or not h.get("column")
            or h.get("op") in _ROBOT_NEG_OPS):
        return None
    cc = _robot_match_cond(h, value, shape=shape)
    if cc is None:
        return None
    cond, param = cc
    sql = f"SELECT COUNT(*) AS n FROM (SELECT 1 FROM {_qi(h['table'])} WHERE {_qi(h['column'])} {cond} LIMIT 1)"
    try:
        _cols, rows, _t = db.run_select(sql, _robot_value_scope(), max_rows=1, timeout_s=5, params={"v": param})
        return int(rows[0][0]) if rows else 0
    except Exception as e:
        print(f"[robot] 値がいまのデータに当たるか確かめられませんでした（続行）: {e}")
        return None


def _robot_value_preview(h: dict, value: str, match: str | None = None,
                         shape: tuple = ("%", "%"), limit: int = 5) -> dict | None:
    """いま当たる値（カードの入力欄の下）。保存する前の値と一致のしかたで、いまのデータの何に当たるか。

    {values: [{v, n}]（多い順に limit 個）, kinds: 当たる値の種類の数, neg: 除く条件か}。
    確かめられない値（数・表の分からない値・形の分からない条件）は None。読み取りだけ・5秒まで。
    """
    if h.get("kind") != "text" or not h.get("table") or not h.get("column"):
        return None
    cc = _robot_match_cond(h, value, match, shape)
    if cc is None:
        return None
    cond, param = cc
    col = _qi(h["column"])
    sql = (f"SELECT v, n, COUNT(*) OVER () AS kinds FROM (SELECT {col} AS v, COUNT(*) AS n "
           f"FROM {_qi(h['table'])} WHERE {col} {cond} GROUP BY 1) ORDER BY n DESC, v LIMIT {int(limit)}")
    try:
        _cols, rows, _t = db.run_select(sql, _robot_value_scope(), max_rows=limit, timeout_s=5, params={"v": param})
    except Exception as e:
        print(f"[robot] いま当たる値を調べられませんでした（続行）: {e}")
        return None
    return {"values": [{"v": "" if r[0] is None else str(r[0]), "n": int(r[1])} for r in rows],
            "kinds": int(rows[0][2]) if rows else 0, "neg": h.get("op") in _ROBOT_NEG_OPS}


def _robot_search_choices(h: dict, q: str, limit: int = 20) -> list[str]:
    """文字の値の候補を、データから探す（打った文字を含む値を多い順に limit 件。空なら多い順）。

    控えに値の一覧が無い列（種類が20を超える・大きな表）でも候補を出すため。部分一致の言葉（LIKE）には出さない。
    """
    if (h.get("kind") != "text" or not h.get("table") or not h.get("column")
            or h.get("op") in _ROBOT_LIKE_OPS):
        return []
    col = _qi(h["column"])
    where = f"{col} IS NOT NULL" + (f" AND {col} LIKE :q ESCAPE '\\'" if q else "")
    sql = (f"SELECT {col} AS v, COUNT(*) AS n FROM {_qi(h['table'])} WHERE {where} "
           f"GROUP BY 1 ORDER BY n DESC LIMIT {int(limit)}")
    try:
        _cols, rows, _t = db.run_select(sql, _robot_value_scope(), max_rows=limit, timeout_s=5,
                                        params={"q": "%" + _robot_like_escape(q) + "%"} if q else None)
    except Exception as e:
        print(f"[robot] 候補をデータから探せませんでした（続行）: {e}")
        return []
    return [str(r[0]) for r in rows if r and r[0] is not None]


def _robot_current_values(robot: dict) -> dict:
    """あとで変えられる値（昔の穴も）の、いまの値 {hN: 値}。カードで決めた値 → 昔の定期実行の値 → 登録時の値。"""
    sch_vals = _robot_schedule_norm(robot)["values"]
    out = {}
    for h in robot.get("holes") or []:
        if not isinstance(h, dict) or h.get("kind") == "date" or not h.get("key"):
            continue
        v = h.get("value")
        if v in (None, ""):
            v = sch_vals.get(h["key"]) or h.get("sample") or ""
        out[h["key"]] = str(v)
    return out


def _robot_value_choices(h: dict) -> list[str]:
    """文字の値の入力の候補（その列に入っている値。表の一覧の控えから）。"""
    if (h.get("kind") != "text" or not h.get("table") or not h.get("column")
            or h.get("op") in ("LIKE", "NOT LIKE", "GLOB", "NOT GLOB")):     # 部分一致の言葉には候補を出さない
        return []
    try:
        for p in db.list_db_files():
            prof_t = (catalog.profile_db(p).get("tables") or {}).get(h["table"])
            if prof_t:
                vals = ((prof_t.get("col_stats") or {}).get(h["column"]) or {}).get("values") or []
                return [str(v[0]) for v in vals if isinstance(v, (list, tuple)) and v and v[0] is not None][:50]
    except Exception:
        return []
    return []


def _robot_card_modes(cls: str) -> list[dict]:
    """カードで選べる「実行日で変わる値」の扱い（その値の種類に合うもの）。数を持つ扱いは数を別の欄で入れる（param）。"""
    out = [{"mode": "fixed", "label": "固定のまま（登録時の値）", "group": "", "param": False}]
    for group, modes in _ROBOT_MODE_GROUPS:
        gname = "日付だけ動かす（時刻はそのまま）" if cls == "datetime" and group == "月・週・日" else group
        for mode in modes:
            if cls in ROBOT_DATE_MODES[mode][1]:
                param = mode in ROBOT_DATE_N_MAX
                out.append({"mode": mode, "label": ("◯" + ROBOT_DATE_MODES[mode][0]) if param else _robot_mode_label(mode, cls),
                            "group": gname, "param": param})
    return out


# --- 実行日で変わる値 ---------------------------------------------------------------
# 手順の中の日付らしい値に「先月／今月／前日／今日／先週」の扱いを付けると、実行のたびに
# 実行日から計算して差し込む。利用者は date('now','-1 month') のようなSQLを書かなくてよい。
# 値の形（2026-08 / 2026/08/01 / 2026年8月 …）は元の書き方のまま保つ。

#: 扱い → (画面の言い方, 使える値の種類)。month=年月 / day=年月日 / year=年だけ（SQLの数値）/ datetime=日時（時刻つき）
#: 日時の値に日の扱い（前日など）を付けると、日付だけ動かして時刻は元のまま保つ（「前日 8:00〜今日 8:00」のような区切り）
_ROBOT_DAYISH = ("day", "datetime")
ROBOT_DATE_MODES = {
    "last_month": ("先月", ("month", "year")),
    "this_month": ("今月", ("month", "year")),
    "last_month_start": ("先月の初日", _ROBOT_DAYISH),
    "last_month_end": ("先月の末日", _ROBOT_DAYISH),
    "this_month_start": ("今月の初日", _ROBOT_DAYISH),
    "this_month_end": ("今月の末日", _ROBOT_DAYISH),
    "yesterday": ("前日", ("day", "year", "datetime")),
    "today": ("今日", ("day", "year", "datetime")),
    "last_week_start": ("先週の初日（月曜）", _ROBOT_DAYISH),
    "last_week_end": ("先週の末日（日曜）", _ROBOT_DAYISH),
    # 2026-11-21 に足した扱い（直近N日・前回の実行・四半期・年度・前年同月）
    "this_week_start": ("今週の初日（月曜）", _ROBOT_DAYISH),
    "this_q_start": ("今四半期の初日", _ROBOT_DAYISH),
    "this_q_end": ("今四半期の末日", _ROBOT_DAYISH),
    "last_q_start": ("前四半期の初日", _ROBOT_DAYISH),
    "last_q_end": ("前四半期の末日", _ROBOT_DAYISH),
    "this_fy_start": ("今年度の初日", _ROBOT_DAYISH),
    "this_fy_end": ("今年度の末日", _ROBOT_DAYISH),
    "last_fy_start": ("前年度の初日", _ROBOT_DAYISH),
    "last_fy_end": ("前年度の末日", _ROBOT_DAYISH),
    "this_q_first": ("今四半期の最初の月", ("month",)),
    "this_q_last": ("今四半期の最後の月", ("month",)),
    "last_q_first": ("前四半期の最初の月", ("month",)),
    "last_q_last": ("前四半期の最後の月", ("month",)),
    "this_fy_first": ("今年度の最初の月", ("month",)),
    "this_fy_last": ("今年度の最後の月", ("month",)),
    "last_fy_first": ("前年度の最初の月", ("month",)),
    "last_fy_last": ("前年度の最後の月", ("month",)),
    "this_fy": ("今年度", ("year",)),
    "last_fy": ("前年度", ("year",)),
    # 数を持つ扱い（穴の n）。画面では、登録時の値から数えた数で「44日前」のように1つの扱いとして出す
    "days_ago": ("日前", _ROBOT_DAYISH),
    "months_ago": ("か月前", ("month",)),
    "years_ago": ("年前", ("year",)),
    "hours_ago": ("時間前", ("datetime",)),
    "now": ("実行した時刻", ("datetime",)),
    # 前回うまく動いた実行の開始時刻（日の値ならその日）。まだ一度も動いていなければ登録時の値のまま
    "last_run": ("前回の実行", _ROBOT_DAYISH),
}
#: 数を持つ扱いと、その数の上限
ROBOT_DATE_N_MAX = {"days_ago": 3660, "months_ago": 1200, "years_ago": 100, "hours_ago": 8760}
#: 候補の見つけ方。(種類, 正規表現, 書式の作り方)。書式は {Y}=年 {M}=月2桁 {m}=月 {D}=日2桁 {d}=日
_ROBOT_DATE_RES = [
    # 日時（時刻つき）。日付の形より先に見る（中の年月日を、別の値として拾わないように）
    ("datetime", re.compile(r"(?<![0-9])(20[0-9]{2})([-/.])(0?[1-9]|1[0-2])\2(0?[1-9]|[12][0-9]|3[01])([ T])"
                            r"([01]?[0-9]|2[0-3]):([0-5][0-9])(?::([0-5][0-9]))?(?![0-9])"),
     lambda m: ("{Y}" + m.group(2) + ("{M}" if len(m.group(3)) == 2 else "{m}") + m.group(2)
                + ("{D}" if len(m.group(4)) == 2 else "{d}") + m.group(5)
                + ("{H}" if len(m.group(6)) == 2 else "{h}") + ":{I}" + (":{S}" if m.group(8) else ""))),
    ("day", re.compile(r"(?<![0-9])(20[0-9]{2})([-/.])(0?[1-9]|1[0-2])\2(0?[1-9]|[12][0-9]|3[01])(?![0-9])"),
     lambda m: "{Y}" + m.group(2) + ("{M}" if len(m.group(3)) == 2 else "{m}") + m.group(2) + ("{D}" if len(m.group(4)) == 2 else "{d}")),
    ("day", re.compile(r"(?<![0-9])(20[0-9]{2})(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])(?![0-9])"),
     lambda m: "{Y}{M}{D}"),
    ("day", re.compile(r"(20[0-9]{2})年(0?[1-9]|1[0-2])月(0?[1-9]|[12][0-9]|3[01])日"),
     lambda m: "{Y}年" + ("{M}" if len(m.group(2)) == 2 else "{m}") + "月" + ("{D}" if len(m.group(3)) == 2 else "{d}") + "日"),
    ("month", re.compile(r"(?<![0-9])(20[0-9]{2})([-/.])(0?[1-9]|1[0-2])(?![0-9])"),
     lambda m: "{Y}" + m.group(2) + ("{M}" if len(m.group(3)) == 2 else "{m}")),
    ("month", re.compile(r"(?<![0-9])(20[0-9]{2})(0[1-9]|1[0-2])(?![0-9])"),
     lambda m: "{Y}{M}"),
    ("month", re.compile(r"(20[0-9]{2})年(0?[1-9]|1[0-2])月"),
     lambda m: "{Y}年" + ("{M}" if len(m.group(2)) == 2 else "{m}") + "月"),
]
#: SQLの数値のうち、年とみなすもの（文字列・識別子の外にある 20xx）
_ROBOT_YEAR_NUM = re.compile(r"(?<![\w.'\"`\[-])(20[0-9]{2})(?![\w.'\"`\]-])")
_ROBOT_SQL_IDENT2 = re.compile(r"`[^`]*`|\[[^\]]*\]")       # SQLite が受ける別の識別子の書き方
#: 日付を探さない引数（宛先・前の手順の印・AIの解説）
_ROBOT_DATE_SKIP_KEYS = {"result_id", "explanation", "purpose", "to", "cc", "bcc", "reply_to", "to_query"}
_ROBOT_PLACE_NAMES = {"sql": "SQL", "subject": "件名", "body": "本文", "filename": "ファイル名",
                      "title": "題名", "name": "名前"}


def _robot_mode_label(mode: str, cls: str, n=None) -> str:
    """扱いの言い方。年だけの値には「先月の年」のように付ける。数を持つ扱いは「44日前」の形。"""
    if mode in ROBOT_DATE_N_MAX:
        label = f"{n}{ROBOT_DATE_MODES[mode][0]}"
        if mode == "months_ago" and str(n) in ("12", "13"):
            label += "（今月の前年同月）" if str(n) == "12" else "（先月の前年同月）"
        return label
    if mode == "last_run":
        return "前回の実行時刻" if cls == "datetime" else "前回の実行日"
    label = ROBOT_DATE_MODES[mode][0]
    return label + "の年" if cls == "year" and mode not in ("this_fy", "last_fy") else label


def _robot_fiscal_start() -> int:
    """年度・四半期の始まりの月（config.ROBOT_FISCAL_START_MONTH。おかしな値なら4月）。"""
    try:
        m = int(getattr(config, "ROBOT_FISCAL_START_MONTH", 4))
    except (TypeError, ValueError):
        m = 4
    return m if 1 <= m <= 12 else 4


def _robot_add_months(d, k: int):
    """月の初日 d から k か月ずらした月の初日。"""
    from datetime import date
    y, m = divmod(d.year * 12 + (d.month - 1) + int(k), 12)
    return date(y, m + 1, 1)


def _robot_date_resolve(mode: str, now: datetime, n=None):
    """扱い → その日（date）。month/year の扱いでは年と月だけ使う。n は数を持つ扱い（◯日前など）の数。

    時刻を使う扱い（◯時間前・実行した時刻・前回の実行）は _robot_when が受け持つ。
    """
    import calendar
    from datetime import date, timedelta
    d = now.date() if isinstance(now, datetime) else now
    first = d.replace(day=1)
    if mode in ("last_month", "last_month_start"):
        return (first - timedelta(days=1)).replace(day=1)
    if mode == "last_month_end":
        return first - timedelta(days=1)
    if mode in ("this_month", "this_month_start"):
        return first
    if mode == "this_month_end":
        return d.replace(day=calendar.monthrange(d.year, d.month)[1])
    if mode == "yesterday":
        return d - timedelta(days=1)
    if mode == "today":
        return d
    if mode == "last_week_start":
        return d - timedelta(days=d.weekday() + 7)
    if mode == "last_week_end":
        return d - timedelta(days=d.weekday() + 1)
    if mode == "this_week_start":
        return d - timedelta(days=d.weekday())
    if mode == "days_ago":
        return d - timedelta(days=int(n))
    if mode == "months_ago":
        return _robot_add_months(first, -int(n))
    if mode == "years_ago":
        return date(d.year - int(n), 1, 1)
    # 四半期・年度は、年度の始まりの月から3か月ずつ区切る（4月始まりなら 4〜6月が第1四半期）
    fs = _robot_fiscal_start()
    q0 = _robot_add_months(first, -(((d.month - fs) % 12) % 3))     # 今四半期の初日
    fy0 = date(d.year if d.month >= fs else d.year - 1, fs, 1)      # 今年度の初日
    if mode in ("this_q_start", "this_q_first"):
        return q0
    if mode in ("this_q_end", "this_q_last"):
        return _robot_add_months(q0, 3) - timedelta(days=1)
    if mode in ("last_q_start", "last_q_first"):
        return _robot_add_months(q0, -3)
    if mode in ("last_q_end", "last_q_last"):
        return q0 - timedelta(days=1)
    if mode in ("this_fy_start", "this_fy_first"):
        return fy0
    if mode in ("this_fy_end", "this_fy_last"):
        return _robot_add_months(fy0, 12) - timedelta(days=1)
    if mode in ("last_fy_start", "last_fy_first"):
        return _robot_add_months(fy0, -12)
    if mode in ("last_fy_end", "last_fy_last"):
        return fy0 - timedelta(days=1)
    if mode == "this_fy":
        return date(fy0.year, 1, 1)          # 年度は始まった年で呼ぶ（2026年4月〜2027年3月 = 2026年度）
    if mode == "last_fy":
        return date(fy0.year - 1, 1, 1)
    raise ValueError(f"日付の扱い「{mode}」を知りません。")


def _robot_fmt_date(fmt: str, d) -> str:
    """書式に当てはめる。{Y}年 {M}月2桁 {m}月 {D}日2桁 {d}日、日時なら {H}時2桁 {h}時 {I}分2桁 {S}秒2桁。"""
    hh, mi, ss = getattr(d, "hour", 0), getattr(d, "minute", 0), getattr(d, "second", 0)
    return (fmt.replace("{Y}", f"{d.year:04d}").replace("{M}", f"{d.month:02d}").replace("{m}", str(d.month))
            .replace("{D}", f"{d.day:02d}").replace("{d}", str(d.day))
            .replace("{H}", f"{hh:02d}").replace("{h}", str(hh)).replace("{I}", f"{mi:02d}").replace("{S}", f"{ss:02d}"))


def _robot_dt_parts(value) -> tuple:
    """日時の値 → (年, 月, 日, 時, 分, 秒)。無い部分は 0。"""
    nums = [int(x) for x in re.findall(r"[0-9]+", str(value or ""))][:6]
    return tuple((nums + [0] * 6)[:6])


def _robot_mode_n(h: dict):
    """数を持つ扱いの数（◯日前の日数など）。数でない・範囲の外なら ValueError。それ以外の扱いは None。"""
    mode = str(h.get("mode") or "")
    if mode not in ROBOT_DATE_N_MAX:
        return None
    try:
        n = int(h.get("n"))
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= ROBOT_DATE_N_MAX[mode]:
        raise ValueError(f"日付の扱い「{_robot_mode_label(mode, str(h.get('cls') or ''), '◯')}」の数が正しくありません。")
    return n


def _robot_when(h: dict, now: datetime, prev: datetime | None = None):
    """kind="date" の穴の、その実行での日（date）か日時（datetime）。「前回の実行」で前回がまだ無ければ None。

    prev … 前回うまく動いた実行の開始時刻（_robot_prev_run）。扱いが壊れていれば ValueError。
    """
    from datetime import timedelta
    mode, cls = str(h.get("mode") or ""), str(h.get("cls") or "day")
    if mode not in ROBOT_DATE_MODES:
        raise ValueError(f"日付の扱い「{mode}」を知りません。")
    n = _robot_mode_n(h)
    if mode == "last_run":
        if prev is None:
            return None
        return prev.replace(microsecond=0) if cls == "datetime" else prev.date()
    if mode == "now":
        return now.replace(microsecond=0)
    if mode == "hours_ago":
        return (now - timedelta(hours=n)).replace(microsecond=0)
    d = _robot_date_resolve(mode, now, n)
    if cls == "datetime":            # 日の扱い: 日付だけ動かし、時刻は登録時のまま
        _y, _mo, _d, hh, mi, ss = _robot_dt_parts(h.get("sample"))
        return datetime(d.year, d.month, d.day, min(hh, 23), min(mi, 59), min(ss, 59))
    return d


def _robot_date_text(h: dict, now: datetime, prev: datetime | None = None) -> str:
    """kind="date" の穴の、その実行での値。前回がまだ無い「前回の実行」は登録時の値。扱いが壊れていれば ValueError。"""
    if h.get("mode") == "fixed":            # カードで「固定のまま」にした値
        return str(h.get("sample") or "")
    v = _robot_when(h, now, prev)
    if v is None:
        return str(h.get("sample") or "")
    return _robot_fmt_date(str(h.get("fmt") or "{Y}-{M}-{D}"), v)


def _robot_date_text_safe(h: dict, now: datetime, prev: datetime | None = None) -> str:
    """画面に見せる用。robots.json を手で壊されていても一覧を止めない。"""
    try:
        return _robot_date_text(h, now, prev)
    except (ValueError, TypeError):
        return "?"


def _robot_prev_run(robot: dict) -> datetime | None:
    """前回うまく動いた実行の開始時刻（手動・定期を問わない）。実行履歴から取る。無ければ None。

    失敗した回は数えない（その回に届かなかった分を、次にうまく動いた回で拾うため）。
    開始時刻（started）を持たない昔の履歴は、終わった時刻（at）で代える。
    """
    for h in reversed([x for x in (robot.get("history") or []) if isinstance(x, dict)]):
        if h.get("ok"):
            return parse_dt(h.get("started") or h.get("at"))
    return None


#: 比べている相手が「年・日付」らしいかの目印（列名・関数・日本語の列名）
#: y / yr / yy / yyyy は、年を短い別名にしたもの（strftime('%Y', d) AS y など。AIがよく書く）
_ROBOT_YEARISH = re.compile(r"(?i)year|date|time|strftime|%Y|nendo|fiscal|(?<![a-z])fy"
                            r"|(?<![a-z0-9_])(?:y|yr|yy|yyyy)(?![a-z0-9_])|年|日|月|期")
#: 比べる相手そのものが年の数値（2026 = 2026 のように、年どうしを比べている）
_ROBOT_YEAR_TAIL = re.compile(r"(?<![\w.])20[0-9]{2}\s*\Z")
_ROBOT_CMP_TAIL = re.compile(r"(?:=|==|<>|!=|<=|>=|<|>)\s*\Z")
_ROBOT_SQL_KEYWORD = re.compile(r"(?i)\b(?:where|and|or|on|having|when|select|case)\b")


def _robot_bare_year_ok(text: str, pos: int) -> bool:
    """SQL の裸の 20xx が、本当に「年」として比べられているか。

    裸の数値は、実行日の年に置き換える値として拾う（strftime('%Y', 日付) = 2026 など）。
    ところが「顧客ID = 2025」「金額 > 2000」のような、年ではない数値まで拾うと、
    毎年その数値が書き換わり、黙って別の行を取るようになる（気づきにくい）。
    「= / < / >」で比べている形なら、比べる相手（左辺）に年や日付の目印があるときだけ
    年とみなす。比べる形でないもの（IN (2025, 2026) や BETWEEN …）はこれまでどおり拾う。
    拾われた値は、登録の画面の「実行日で変わる値」に並ぶので、人が確かめられる。
    """
    m = _ROBOT_CMP_TAIL.search(text[:pos])
    if not m:
        return True
    left = text[max(0, m.start() - 120):m.start()]
    cut = [k.end() for k in _ROBOT_SQL_KEYWORD.finditer(left)]
    if cut:
        left = left[cut[-1]:]
    return bool(_ROBOT_YEARISH.search(left) or _ROBOT_YEAR_TAIL.search(left))


def _robot_dates_in_text(text: str, sql: bool = False) -> list[tuple]:
    """文字列の中の日付らしい値 [(開始, 終了, 種類, 書式, 値)]。

    SQLなら文字列リテラルの中だけを見て、識別子（"2024" のような列名）は見ない。
    数値の 20xx は年として拾う（LIMIT 2026 のような使い方はまず無い）。
    """
    from datetime import date
    found: list[tuple] = []
    if sql:
        regions = [(m.start(1), m.end(1)) for m in _ROBOT_SQL_STR.finditer(text)]
        skip = [(m.start(), m.end()) for m in _ROBOT_SQL_STR.finditer(text)]
        skip += [(m.start(), m.end()) for m in _ROBOT_SQL_IDENT.finditer(text)]
        skip += [(m.start(), m.end()) for m in _ROBOT_SQL_IDENT2.finditer(text)]
        for m in _ROBOT_YEAR_NUM.finditer(text):
            if any(a <= m.start() < b for a, b in skip):
                continue
            if not _robot_bare_year_ok(text, m.start()):
                continue                       # ID や金額など、年ではない数値
            found.append((m.start(), m.end(), "year", "{Y}", m.group(1)))
        # '2026' のように、文字列の中身が年だけのもの（strftime('%Y', ...) = '2026'）
        for a0, b0 in regions:
            if re.fullmatch(r"20[0-9]{2}", text[a0:b0]):
                found.append((a0, b0, "year", "{Y}", text[a0:b0]))
    else:
        regions = [(0, len(text))]
    blocked: list[tuple] = []                       # 無い日の範囲。中の年月も拾わない
    for a0, b0 in regions:
        seg = text[a0:b0]
        for cls, rx, build in _ROBOT_DATE_RES:
            for m in rx.finditer(seg):
                a, b = a0 + m.start(), a0 + m.end()
                if any(not (b <= fa or a >= fb) for fa, fb, *_ in found + blocked):
                    continue                        # 年月日の中の年月など、先に見つけたものの内側
                nums = [int(gp) for gp in m.groups() if gp and gp.isdigit()]
                y, mo, dd = (nums + [0, 0])[:3]
                if cls in ("day", "datetime"):
                    try:
                        date(y, mo, dd)
                    except ValueError:
                        blocked.append((a, b))      # 2026-02-30 のような無い日
                        continue
                found.append((a, b, cls, build(m), m.group(0)))
    return sorted(found)


def _robot_date_parts(value: str, cls: str) -> tuple:
    """値 → (年, 月, 日)。無い部分は 0。区切りの無い形（202608 / 20260801）にも効く。"""
    runs = re.findall(r"[0-9]+", value)
    if len(runs) == 1 and len(runs[0]) in (6, 8):
        r = runs[0]
        nums = [int(r[:4]), int(r[4:6])] + ([int(r[6:8])] if len(r) == 8 else [])
    else:
        nums = [int(x) for x in runs]
    nums = (nums + [0, 0, 0])[:3]
    if cls == "year":
        return (nums[0], 0, 0)
    if cls == "month":
        return (nums[0], nums[1], 0)
    return (nums[0], nums[1], nums[2])


#: 初期値を当てるときに見る順（先に当たったものにする）。よく使う扱いを先に
_ROBOT_SUGGEST_ORDER = ["last_month_start", "last_month_end", "this_month_start", "this_month_end",
                        "yesterday", "today", "last_week_start", "last_week_end", "last_month", "this_month",
                        "this_week_start", "last_q_start", "last_q_end", "this_q_start", "this_q_end",
                        "last_fy_start", "last_fy_end", "this_fy_start", "this_fy_end",
                        "last_q_first", "last_q_last", "this_q_first", "this_q_last",
                        "last_fy_first", "last_fy_last", "this_fy_first", "this_fy_last"]


def _robot_date_suggest(value: str, cls: str, base: datetime) -> str:
    """登録時の値が、質問した時刻から見て「先月」などに当たるなら、その扱いを初期値にする。

    日時の値は、質問した時刻のちょうど◯時間前（前後3分）なら「◯時間前」（0時間なら「実行した時刻」）、
    そうでなければ日付だけで見る（時刻は元のまま）。戻り値は扱いの名前で、数を持つ扱いは "hours_ago:3" の形。
    当たらなければ "fixed"。
    """
    order = _ROBOT_SUGGEST_ORDER
    if cls == "year":
        order = ["this_month", "last_month"]          # 年だけなら「今年」「去年」に当たるもの
    if cls == "datetime":
        try:
            v = datetime(*_robot_dt_parts(value))
        except ValueError:
            return "fixed"
        hours = (base - v).total_seconds() / 3600
        n = round(hours)
        if abs(hours - n) * 60 <= 3:
            if n == 0:
                return "now"
            if 1 <= n <= 168:
                return f"hours_ago:{n}"
    parts = _robot_date_parts(value, cls)
    for mode in order:
        if cls not in ROBOT_DATE_MODES[mode][1]:
            continue
        d = _robot_date_resolve(mode, base)
        got = ((d.year, d.month, d.day) if cls in ("day", "datetime") else (d.year, d.month, 0) if cls == "month"
               else (d.year, 0, 0))
        if got == parts:
            return mode
    return "fixed"


def _robot_path_get(root, path: list):
    """引数の中の入れ子の位置（["files", 0, "filename"] のような道順）の親と最後の鍵。"""
    node = root
    for p in path[:-1]:
        node = node[p]
    return node, path[-1]


#: 登録画面で、値の前後に見せる文字数
_ROBOT_CTX = 40


def _robot_ctx(text: str, cut: bool, left: bool) -> str:
    """値の前後の文（改行や続く空白は1つの空白に）。途中で切ったほうに … を付ける。"""
    t = re.sub(r"\s+", " ", text)
    if not cut:
        return t
    return "…" + t if left else t + "…"


def _robot_date_candidates(steps: list[dict]) -> list[dict]:
    """手順の中の日付らしい値 [{step, path, a, b, cls, fmt, value, place}]。入れ子の引数も見る。"""
    out: list[dict] = []
    ids = {rid for s in steps for rid in _as_ids(s.get("produced"))}
    for i, s in enumerate(steps):
        def walk(v, path):
            if any(isinstance(p, str) and p in _ROBOT_DATE_SKIP_KEYS for p in path):
                return
            if isinstance(v, str):
                if v in ids or not v.strip():
                    return
                key = next((p for p in reversed(path) if isinstance(p, str)), "")
                for a, b, cls, fmt, val in _robot_dates_in_text(v, sql=(key == "sql")):
                    out.append({"step": i, "path": list(path), "a": a, "b": b, "cls": cls, "fmt": fmt,
                                "value": val, "place": f"手順{i + 1} {_ROBOT_PLACE_NAMES.get(key, key)}",
                                # 登録画面で「どこの値か」を見せる前後の文
                                "before": _robot_ctx(v[max(0, a - _ROBOT_CTX):a], a > _ROBOT_CTX, left=True),
                                "after": _robot_ctx(v[b:b + _ROBOT_CTX], b + _ROBOT_CTX < len(v), left=False)})
            elif isinstance(v, list):
                for k, x in enumerate(v):
                    walk(x, path + [k])
            elif isinstance(v, dict):
                for k, x in v.items():
                    walk(x, path + [k])
        walk(s.get("arguments") or {}, [])
    return out


def _robot_group_key(value: str, cls: str) -> str:
    """同じ日付を指す値をまとめる鍵（2026-11 と 2026年11月 のように書き方が違っても、同じ年月なら同じ鍵）。"""
    if cls == "datetime":
        return "datetime:" + "-".join(str(x) for x in _robot_dt_parts(value))
    y, m, d = _robot_date_parts(value, cls)
    return f"{cls}:{y}-{m}-{d}"


def _robot_date_title(value: str, cls: str) -> str:
    """書き方によらない読み方（2026年11月 / 2026年11月21日（土） / 2026年11月21日（土） 08:00 / 2026年）。"""
    from datetime import date
    if cls == "year":
        return f"{_robot_date_parts(value, cls)[0]}年"
    if cls == "month":
        y, m, _ = _robot_date_parts(value, cls)
        return f"{y}年{m}月"
    y, m, d, hh, mi, _s = _robot_dt_parts(value) if cls == "datetime" else (*_robot_date_parts(value, cls), 0, 0, 0)
    try:
        wd = "月火水木金土日"[date(y, m, d).weekday()]
    except ValueError:
        return value
    return f"{y}年{m}月{d}日（{wd}）" + (f" {hh:02d}:{mi:02d}" if cls == "datetime" else "")


#: 登録画面のプルダウンのまとまりと並び。ROBOT_DATE_MODES の扱いを全部、どれか1つに入れる
_ROBOT_MODE_GROUPS = [
    ("月・週・日", ["last_month", "this_month", "last_month_start", "last_month_end", "this_month_start",
                   "this_month_end", "yesterday", "today", "last_week_start", "last_week_end", "this_week_start"]),
    ("さかのぼる", ["days_ago", "hours_ago", "months_ago", "years_ago", "now"]),
    ("四半期", ["last_q_start", "last_q_end", "this_q_start", "this_q_end",
              "last_q_first", "last_q_last", "this_q_first", "this_q_last"]),
    ("年度", ["last_fy_start", "last_fy_end", "this_fy_start", "this_fy_end",
            "last_fy_first", "last_fy_last", "this_fy_first", "this_fy_last", "this_fy", "last_fy"]),
    ("前回の実行から", ["last_run"]),
]


def _robot_n_for(mode: str, value: str, cls: str, base: datetime):
    """数を持つ扱いの数を、登録時の値と質問した時刻から数える（44日前なら 44）。名前のある扱いと重なる数・数えられないときは None。"""
    from datetime import date
    try:
        if mode == "days_ago":
            y, m, d = _robot_date_parts(value, "day")
            n = (base.date() - date(y, m, d)).days
            return n if 2 <= n <= ROBOT_DATE_N_MAX[mode] else None       # 0=今日・1=前日 は名前のある扱いで
        if mode == "hours_ago":
            n = round((base - datetime(*_robot_dt_parts(value))).total_seconds() / 3600)
            return n if 1 <= n <= ROBOT_DATE_N_MAX[mode] else None
        if mode == "months_ago":
            y, m, _ = _robot_date_parts(value, "month")
            n = (base.year * 12 + base.month) - (y * 12 + m)
            return n if 2 <= n <= ROBOT_DATE_N_MAX[mode] else None       # 0=今月・1=先月 は名前のある扱いで
        if mode == "years_ago":
            n = base.year - _robot_date_parts(value, "year")[0]
            return n if 1 <= n <= ROBOT_DATE_N_MAX[mode] else None
    except (ValueError, TypeError):
        return None
    return None


def _robot_date_options(g: dict, now: datetime) -> list[dict]:
    """1行の扱いの候補。各候補に、今日実行したときの値（preview）を、行の値の書き方ごと（previews）に付ける。

    数を持つ扱い（◯日前など）は、登録時の値と質問した時刻から数えた数で1つの候補にする（44日前など）。
    hint はプルダウンの横に出す一言（「今日なら 2026-10」。前回の実行は初回の値も書く）。
    """
    cls, base, values = g["cls"], g["base"], g["values"]
    opts = [{"mode": "fixed", "label": "固定のまま", "group": "", "preview": g["value"],
             "previews": {v: v for v in values}, "hint": "（変わりません）"}]
    for group, modes in _ROBOT_MODE_GROUPS:
        if cls == "datetime" and group == "月・週・日":
            group = "日付だけ動かす（時刻はそのまま）"
        for mode in modes:
            if cls not in ROBOT_DATE_MODES[mode][1]:
                continue
            n = None
            if mode in ROBOT_DATE_N_MAX:
                n = _robot_n_for(mode, g["value"], cls, base)
                if n is None:
                    continue
            previews = {v: _robot_date_text_safe({"mode": mode, "cls": cls, "n": n, "fmt": g["fmts"][v], "sample": v}, now)
                        for v in values}
            preview = previews[g["value"]]
            hint = f"今日なら {preview}"
            if mode == "last_run":
                hint = f"初回は登録時の {preview}。2回目からは前回うまく動いた実行の{'時刻' if cls == 'datetime' else '日'}"
            opts.append({"mode": f"{mode}:{n}" if n is not None else mode, "label": _robot_mode_label(mode, cls, n),
                         "group": group, "preview": preview, "previews": previews, "hint": hint})
    return opts


def _robot_suggest_yoy(groups: list[dict]) -> None:
    """前年同月の組を当てる。「先月」などにした年月の、ちょうど1年前の年月が固定のままなら「13か月前」などにする。

    前年同月と比べる表を毎月出すロボットで、前年の側だけ固定のまま残ると、翌月から比べる月がずれる（気づきにくい）。
    年だけの値（2026 と 2025）も同じに見る。
    """
    rel = set()
    for g in groups:
        if g["suggested"] == "fixed" or g["cls"] not in ("month", "year"):
            continue
        mode, _, n = g["suggested"].partition(":")
        try:
            d = _robot_date_resolve(mode, g["base"], int(n) if n else None)
        except (ValueError, TypeError):
            continue
        rel.add((g["cls"], d.year * 12 + d.month - 1 if g["cls"] == "month" else d.year))
    for g in groups:
        if g["suggested"] != "fixed" or g["cls"] not in ("month", "year"):
            continue
        y, m, _ = _robot_date_parts(g["value"], g["cls"])
        if g["cls"] == "month" and ("month", y * 12 + m - 1 + 12) in rel:
            n = _robot_n_for("months_ago", g["value"], "month", g["base"])
            if n is not None:
                g["suggested"] = f"months_ago:{n}"
        elif g["cls"] == "year" and ("year", y + 1) in rel:
            n = _robot_n_for("years_ago", g["value"], "year", g["base"])
            if n is not None:
                g["suggested"] = f"years_ago:{n}"


def _robot_date_groups(steps: list[dict], base: datetime | None = None, bases: dict | None = None) -> list[dict]:
    """登録画面に出す形。同じ日付を指す値は書き方が違っても1行にまとめ、扱いの候補と「今日ならこの値」、
    どの質問のどの手順のどこにあるか（前後の文つき。where）を添える。

    bases … 手順の番号 → その手順の質問をした時刻。初期値（先月など）はこの時刻から見て当てる
    （古い会話に今日足した質問の値を、会話を始めた日から見て外さないように。2026-11-21 まで base だけで見ていた）。
    """
    now = datetime.now()
    base = base or now
    groups: dict = {}
    for c in _robot_date_candidates(steps):
        key = _robot_group_key(c["value"], c["cls"])
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"key": key, "value": c["value"], "values": [], "fmts": {}, "cls": c["cls"],
                               "fmt": c["fmt"], "title": _robot_date_title(c["value"], c["cls"]),
                               "places": [], "where": [], "base": (bases or {}).get(c["step"]) or base}
        if c["value"] not in g["values"]:
            g["values"].append(c["value"])
            g["fmts"][c["value"]] = c["fmt"]
        if c["place"] not in g["places"]:
            g["places"].append(c["place"])
        g["where"].append({"place": c["place"], "step": c["step"],
                           "question": str(steps[c["step"]].get("question") or "")[:80],
                           "value": c["value"], "before": c["before"], "after": c["after"]})
    out = list(groups.values())
    for g in out:
        g["options"] = _robot_date_options(g, now)
        g["suggested"] = _robot_date_suggest(g["value"], g["cls"], g["base"])
        if g["suggested"] not in {o["mode"] for o in g["options"]}:
            g["suggested"] = "fixed"
    _robot_suggest_yoy(out)
    for g in out:
        g["base"] = g["base"].isoformat(timespec="seconds")
    return out


def _robot_apply_dates(steps: list[dict], chosen: list[dict]) -> list[dict]:
    """選ばれた扱いを、その値の出ている所すべてに {{dN}} で入れる（steps はその場で書き換える）。

    chosen … [{"value": "2026-08", "mode": "last_month"}]。"fixed" は何もしない。戻り値は穴の定義。
    """
    modes: dict = {}
    for ch in chosen:
        if not isinstance(ch, dict):
            continue
        value, mode = str(ch.get("value") or ""), str(ch.get("mode") or "fixed")
        if not value or mode == "fixed":
            continue
        mode, _, n_text = mode.partition(":")            # 数を持つ扱いは "days_ago:44" の形で来る
        if mode not in ROBOT_DATE_MODES:
            raise ValueError(f"日付の扱い「{mode}」は選べません。")
        n = None
        if mode in ROBOT_DATE_N_MAX:
            n = _robot_mode_n({"mode": mode, "n": n_text})
        elif n_text:
            raise ValueError(f"日付の扱い「{mode}」に数は付けられません。")
        modes[value] = (mode, n)
    if not modes:
        return []
    cands = _robot_date_candidates(steps)
    key_of: dict = {}
    holes, picks = [], []
    for c in cands:
        if c["value"] not in modes:
            continue
        mode, n = modes[c["value"]]
        label = _robot_mode_label(mode, c["cls"], n)
        if c["cls"] not in ROBOT_DATE_MODES[mode][1]:
            raise ValueError(f"「{c['value']}」に「{label}」の扱いは付けられません（年月日の値には「先月の初日」などを）。")
        if c["value"] not in key_of:
            key_of[c["value"]] = f"d{len(key_of) + 1}"
            hole = {"key": key_of[c["value"]], "kind": "date", "mode": mode, "fmt": c["fmt"],
                    "cls": c["cls"], "sample": c["value"], "label": label}
            if n is not None:
                hole["n"] = n                           # ◯日前の日数など
            holes.append(hole)
        picks.append((c, key_of[c["value"]]))
    # 選んだ値が手順の中に無ければ（本文を直して消えたなど）何もしない
    # 同じ文字列の中では後ろから置き換える（前を置き換えると位置がずれる）
    for c, key in sorted(picks, key=lambda t: (t[0]["step"], json.dumps(t[0]["path"]), -t[0]["a"])):
        parent, last = _robot_path_get(steps[c["step"]]["arguments"], c["path"])
        text = parent[last]
        parent[last] = text[:c["a"]] + "{{" + key + "}}" + text[c["b"]:]
    return holes


def _robot_show_tokens(text: str, holes: list[dict]) -> str:
    """画面に見せるとき、{{d1}} を〔先月〕のように読める形に。"""
    labels = {h["key"]: f"〔{h.get('label') or h['key']}〕" for h in holes}
    return _ROBOT_HOLE.sub(lambda m: labels.get(m.group(1), m.group(0)), text)


def _robot_mail_steps(steps: list[dict], holes: list[dict] | None = None) -> list[dict]:
    """メールの手順（登録画面で件名・本文を見せて直す／カードで見せる）。"""
    out = []
    for i, s in enumerate(steps):
        if s.get("name") != "compose_email":
            continue
        a = s.get("arguments") or {}
        out.append({"i": i, "subject": _robot_show_tokens(str(a.get("subject") or ""), holes or []),
                    "body": _robot_show_tokens(str(a.get("body") or ""), holes or []),
                    "to": [str(x) for x in (a.get("to") or [])],
                    "attach": [str(x) for x in (a.get("attach_filenames") or [])]})
    return out


def _robot_result_numbers(chat: dict) -> list[str]:
    """元の会話の表に出ていた数字（本文に書いた数字が「結果の値」かを画面で示すため）。"""
    seen: list[str] = []
    for item in (chat.get("render_log") or []):
        if item.get("kind") != "table":
            continue
        for row in (item.get("rows") or [])[:200]:
            for v in (row if isinstance(row, (list, tuple)) else []):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    t = f"{v:g}" if isinstance(v, float) else str(v)
                elif isinstance(v, str) and _ROBOT_NUMBER.fullmatch(v.strip()):
                    t = v.strip()
                else:
                    continue
                if t not in seen:
                    seen.append(t)
                if len(seen) >= 500:
                    return seen
    return seen


def _robot_table_text(item: dict, limit: int = ROBOT_MAIL_TABLE_ROWS, has_attach: bool = True) -> str:
    """結果の表を、メールの本文に貼れる文字の表にする（先頭 limit 行）。"""
    cols = [str(c) for c in (item.get("columns") or [])]
    rows = item.get("rows") or []
    lines = [" | ".join(cols)] if cols else []
    for r in rows[:limit]:
        lines.append(" | ".join("" if v is None else str(v) for v in (r if isinstance(r, (list, tuple)) else [r])))
    text = "\n".join(lines)
    if len(rows) > limit or item.get("truncated"):
        text += (f"\n（先頭 {limit} 行。全体は添付をご覧ください）" if has_attach
                 else f"\n（先頭 {limit} 行。全体はマイエージェントの実行結果の会話をご覧ください）")
    return text


def _robot_append_table(body: str, table: dict | None, has_attach: bool = True) -> str:
    """データを出した手順の表を本文の末尾に付ける。表が無ければそのまま。"""
    if not table or not table.get("columns"):
        return body
    return (body.rstrip() + "\n\n" if body.strip() else "") + _robot_table_text(table, has_attach=has_attach)


#: 本文に付ける表の元にしない道具（宛先探しの表はデータではない。メールの下書きも表を出さない）
_ROBOT_NO_TABLE_TOOLS = {"find_mail_recipients", "compose_email"}


def _robot_fill(args: dict, holes: list[dict], values: dict, idmap: dict, now: datetime | None = None,
                prev: datetime | None = None):
    """穴を埋め、前の手順の result_id を今回のものに付け替える。

    kind="date" は実行日から計算する（「前回の実行」は prev＝前回うまく動いた実行の開始時刻。無ければ登録時の値）。
    昔の「穴」（聞く型）は、値が来ていればそれ、無ければ登録時の値。
    """
    by_key = {h["key"]: h for h in holes}
    now = now or datetime.now()

    def value_of(key: str, in_sql: bool, like: bool = False):
        h = by_key.get(key)
        if h is None:
            raise ValueError(f"穴 {key} の定義がありません。作り直してください。")
        if h.get("kind") == "date":
            return _robot_date_text(h, now, prev)    # 数字と区切りだけなので引用符の心配は無い
        # 実行のときに来た値 → カードで決めた値（あとで変えられる値）→ 登録時の値
        v = (str(values.get(key, "")).strip() or str(h.get("value") or "").strip()
             or str(h.get("sample") or "").strip())
        if not v:
            raise ValueError(f"「{h['label']}」の値がありません。作り直してください。")
        v = _robot_check_value(h, v)
        if h.get("kind") == "number":
            return v
        if like:                               # 含む・で始まる・で終わるは % を付ける（打った % と _ は文字どおり）
            v = _robot_like_value(h.get("match"), v)
        return v.replace("'", "''") if in_sql else v

    def walk(v, arg=None):
        if isinstance(v, str):
            if v in idmap:
                return idmap[v]
            m = _ROBOT_HOLE.fullmatch(v)
            if m and (by_key.get(m.group(1)) or {}).get("kind") == "number" and arg != "sql":
                text = value_of(m.group(1), False)
                return float(text) if "." in text else int(text)
            if arg == "sql":
                v = _robot_sql_to_like(v, holes)
            return _ROBOT_HOLE_FILL.sub(lambda mm: value_of(mm.group(1), arg == "sql", bool(mm.group(2))), v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x, k) for k, x in v.items()}
        return v

    return {k: walk(v, k) for k, v in (args or {}).items()}


def _robot_missing_tables(robot: dict) -> list[str]:
    """手順のSQLが使う表のうち、いま無いもの（改名・削除された）。

    表の一覧が1つでも読めなかったときは、この点検そのものを見送る（空を返す）。
    読めなかった分を「無い」と数えると、取り込み中に少し待たされただけで
    ふつうに動くロボットが「改名・削除された可能性」と言われて止まってしまう。
    本当に無ければ、このあとのSQLの実行で分かる。
    """
    want = _robot_live_tables(robot)       # 飛ばす行だけが使う表は見ない（その表が消えていても、残りは動く）
    if not want:
        return []
    have: set = set()
    for f in db.list_db_files():
        try:
            have |= set(catalog.profile_db(f)["tables"].keys())
        except Exception as e:
            print(f"[robot] {f.name} の表の一覧を読めなかったので、存否の点検を見送りました: {e}")
            return []
    return [t for t in want if t not in have]


def _robots_using(table: str) -> list[dict]:
    """その表を使う、全利用者のマイロボット（表の削除の下見に載せる。消さない）。"""
    out = []
    try:
        dirs = [d for d in config.USER_META_DIR.iterdir() if d.is_dir()]
    except OSError:
        return out
    for d in sorted(dirs):
        p = d / "robots.json"
        if not p.exists():
            continue
        data = _read_json(p)
        for r in (data.get("robots") if isinstance(data, dict) else None) or []:
            if isinstance(r, dict) and table in (r.get("tables") or []):
                out.append({"db": d.name, "text": f"{d.name} のマイロボット「{r.get('name')}」"})
    return out


def _robots_using_tool(name: str) -> list[dict]:
    """その道具（ユーザー定義ツール）を手順に持つ、全利用者のマイロボット。

    道具を消す・名前を変えると、その手順は次の実行で「知らない道具です」で止まる。
    こちらから直せないので（作り直すのは本人）、消す前に必ず知らせる。
    """
    out = []
    if not name:
        return out
    try:
        dirs = [d for d in config.USER_META_DIR.iterdir() if d.is_dir()]
    except OSError:
        return out
    for d in sorted(dirs):
        p = d / "robots.json"
        if not p.exists():
            continue
        data = _read_json(p)
        for r in (data.get("robots") if isinstance(data, dict) else None) or []:
            steps = (r.get("steps") if isinstance(r, dict) else None) or []
            if any(isinstance(s, dict) and s.get("name") == name for s in steps):
                out.append({"db": d.name, "text": f"{d.name} のマイロボット「{r.get('name')}」"})
    return out


def _robots_rename_table(old: str, new: str, others=()) -> int:
    """全利用者のマイロボットで、改名した表への参照を付け替える。戻り値は本数。

    使う表の一覧（tables）は、実行前の点検（_robot_missing_tables）と削除の下見が
    見る場所なので、まずそこを差し替える。手順の中身は道具ごとに引数の形が違うので
    個別に追わず、手順をまとめて文字列に直してから境界つきで置換する
    （カタログの改名で全文を通すのと同じやり方。道具が増えても追随できる）。
    本人の保存や実行の書き戻しと重ならないよう、robots.json と同じ鍵の中で読み書きする。
    """
    root = config.USER_META_DIR
    if not root.exists():
        return 0
    hit = 0
    with _robots_lock:
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            p = d / "robots.json"
            if not p.exists():
                continue
            data = _read_json(p)
            if not isinstance(data, dict) or not isinstance(data.get("robots"), list):
                # 読めないファイルには書かない（空と見なして上書きすると、
                # そのひとの他のロボットまで消える）
                print(f"[robot] 改名の付け替えを見送りました（読めません）: {p}")
                continue
            changed = False
            for r in data["robots"]:
                if not isinstance(r, dict) or old not in (r.get("tables") or []):
                    continue
                r["tables"] = [new if t == old else t for t in r["tables"]]
                try:
                    r["steps"] = json.loads(_rename_in_text(
                        json.dumps(r.get("steps") or [], ensure_ascii=False),
                        old, new, others=others))
                except (TypeError, ValueError) as e:
                    # 手順が読めない形（手で編集した等）。表の一覧だけ直して先へ進む
                    print(f"[robot] 手順の付け替えを見送りました（{e}）: {p}")
                changed = True
                hit += 1
            if changed:
                _write_json(p, data)
    return hit


def _robot_filled_note(h: dict, values: dict, now: datetime, prev: datetime | None) -> str:
    """会話の先頭に残す「先月＝2026-08」の1つ分。「前回の実行」で前回がまだ無ければ、登録時の値で動いたことも書く。"""
    if h.get("kind") != "date":
        v = values.get(h['key'], '') or h.get('value') or h.get('sample', '')
        m = h.get("match") or ""
        how = f"（{ROBOT_MATCHES[m]}）" if m in _ROBOT_LIKE_MATCHES else ""
        return f"{h['label']}＝{v}{how}"
    text = f"{h['label']}＝{_robot_date_text_safe(h, now, prev)}"
    if h.get("mode") == "last_run" and prev is None:
        text += "（初回のため登録時の値）"
    return text


def _robot_run(robot: dict, values: dict, test: dict | None = None) -> tuple[dict, bool, str]:
    """新しい会話の中で手順を順に実行する。AIは呼ばない。戻り値は (会話, 成否, 一言)。

    test … 管理者の試運転 {"mail_to": [宛先], "owner": 登録した利用者}。メールの宛先を差し替え、
           手順ごとの所要時間を会話の末尾に出す（chat["timings"] にも残す）。
    """
    rag.set_current_user(g.user)
    results.new_turn()
    scope = build_scope({f.name: [] for f in db.list_db_files()})
    holes = robot.get("holes") or []
    now = datetime.now()
    prev = _robot_prev_run(robot)          # 「前回の実行」の扱いに使う（前回うまく動いた実行の開始時刻）
    # 会話の先頭に「先月＝2026-08 として動きました」を残す（何を見た結果かが後から分かる）
    filled = "、".join(_robot_filled_note(h, values, now, prev) for h in holes)
    if test:
        text = (f"マイロボット「{robot.get('name')}」（{test.get('owner')} の登録）を管理者として試運転"
                + (f"（{filled}）" if filled else ""))
    else:
        text = (f"マイロボット「{robot.get('name')}」を実行"
                + (f"（{filled}）" if filled else ""))
    chat = {"id": None, "created_at": "",
            "title": (f"🤖 試運転: {robot.get('name')}（{test.get('owner')}） {datetime.now():%m/%d %H:%M}" if test
                      else f"🤖 {robot.get('name')} {datetime.now():%m/%d %H:%M}"),
            "messages": [llm.user_message(text)],
            "render_log": [{"role": "user", "kind": "text", "content": text,
                            "at": chats.now()}],
            # 実行結果の会話の印（履歴で隠せる・ふつうの会話とは別に数える）
            "robot": str(robot.get("id") or "robot")}
    _persist(chat)
    # 質問と同じく、実行前に元ファイルへ追随させる。ただし対象はこのロボットが使う表だけ
    # （無関係な表のスクレイピングまで待たされないように）。表を使わない手順だけなら何もしない。
    # 使う表がビューなら、その元の表も追随させる（jobs 側が足す。used にはビューの名前しか無い）
    used = set(_robot_live_tables(robot))
    if used:
        _realtime_refresh([dict(s, tables=[t for t in s.get("tables") or [] if t in used])
                           for s in scope])

    idmap: dict = {}
    ok, message = True, ""
    steps = robot.get("steps") or []
    data_table = None                     # データを出した手順の、最後の表（本文に付ける用）
    timings: list[dict] = []              # 手順ごとの所要時間（試運転で負荷を見る）
    skipped = sum(1 for s in steps if s.get("off"))
    for i, step in enumerate(steps, 1):
        if step.get("off"):
            continue                      # カードでチェックを外した行の手順は飛ばす（番号は詰めない＝詳細の「手順N」と合う）
        label = TOOL_LABELS.get(step.get("name"), step.get("name"))
        try:
            args = _robot_fill(step.get("arguments") or {}, holes, values, idmap, now, prev)
            shown_args = args                 # 会話に残す引数（表を付ける前）
            if step.get("name") == "compose_email" and robot.get("mail_table"):
                # 本文の数字は登録時のままなので、結果の表を末尾に付けて毎回新しい数字を届ける。
                # 会話の道具の引数には付ける前の本文を残す（実行結果の会話からロボットを作り直しても焼き付かない）
                args = dict(args)
                args["body"] = _robot_append_table(str(args.get("body") or ""), data_table,
                                                   has_attach=bool(args.get("attach_filenames")))
            if test and step.get("name") == "compose_email":
                # 試運転: 宛先は全部、管理者が入れたアドレスに。件名と本文で試運転だと分かるように
                args = dict(args)
                orig = [str(x) for k in ("to", "cc", "bcc") for x in (args.get(k) or [])]
                args["to"], args["cc"], args["bcc"] = list(test.get("mail_to") or []), [], []
                args["subject"] = "[試運転] " + str(args.get("subject") or "")
                args["body"] = (f"これは管理者の試運転です。本来の宛先: {', '.join(orig) or '（無し）'}\n\n"
                                + str(args.get("body") or ""))
            if step.get("name") in tools.FOLDER_TOOLS:
                # フォルダ出力はロボットの決めごとが優先（元の会話の指定より）
                args["save_to_folder"] = bool(robot.get("folder_out"))
                if args["save_to_folder"]:
                    args["folder_stamp"] = robot.get("folder_stamp") is not False
                    args["folder_overwrite"] = bool(robot.get("folder_overwrite"))
                else:
                    args.pop("folder_stamp", None)
                    args.pop("folder_overwrite", None)
        except ValueError as e:
            ok, message = False, f"手順{i}（{label}）: {e}"
            chat["render_log"].append({"role": "assistant", "kind": "error", "message": message})
            break
        call = {"id": f"robot_{i}", "name": step["name"],
                "arguments": json.dumps(args, ensure_ascii=False)}
        chat["messages"].append({"role": "assistant", "content": None,
                                 "tool_calls": [{"id": call["id"], "type": "function",
                                                 "function": {"name": call["name"],
                                                              "arguments": json.dumps(shown_args, ensure_ascii=False)}}]})
        chat["render_log"].extend(_call_previews([call], scope, text))
        before_log = len(chat["render_log"])
        t0 = time.perf_counter()
        _execute(chat, [call], scope)
        any_tbl = next((it for it in reversed(chat["render_log"][before_log:])
                        if it.get("kind") == "table" and it.get("columns")), None)
        timings.append({"i": i, "label": label, "sec": round(time.perf_counter() - t0, 2),
                        "rows": len(any_tbl.get("rows") or []) if any_tbl is not None else None})
        if step.get("name") not in _ROBOT_NO_TABLE_TOOLS and any_tbl is not None:
            data_table = any_tbl
        content = next((m.get("content") for m in reversed(chat["messages"])
                        if m.get("role") == "tool" and m.get("tool_call_id") == call["id"]), "")
        try:
            data = json.loads(content or "")
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict) and data.get("error"):
            ok, message = False, f"手順{i}（{label}）で止まりました: {data['error']}"
            break
        # この手順が返した result_id を、登録時のものと出てきた順で対応付ける
        for old, new in zip(_as_ids(step.get("produced")), _robot_result_ids(data)):
            idmap[old] = new
    final = (f"マイロボット「{robot.get('name')}」の {len(steps) - skipped} 手順を実行しました。"
             + (f"（{skipped} 手順は飛ばす設定です）" if skipped else "")
             if ok else f"⚠ {message}（それより前の手順の結果は上に出ています）")
    if test:
        final += "\n所要時間: " + _robot_timings_text(timings)
    chat["messages"].append({"role": "assistant", "content": final})
    chat["render_log"].append({"role": "assistant", "kind": "text", "content": final})
    chat["timings"] = timings
    _persist(chat)
    return chat, ok, message or final


def _robot_timings_text(timings: list[dict]) -> str:
    """「手順1 SQL実行 0.8秒・412行 ／ 手順2 Excel 1.2秒 ／ 合計 2.1秒」の形。"""
    parts = [f"手順{t['i']} {t['label']} {t['sec']:.1f}秒" + (f"・{t['rows']}行" if t.get("rows") is not None else "")
             for t in timings]
    return " ／ ".join(parts + [f"合計 {sum(t['sec'] for t in timings):.1f}秒"]) if timings else "（手順なし）"


def _robot_folder_defaults(steps: list[dict]) -> dict:
    """フォルダ出力の決めごとの初期値。元の会話でAIが付けた指定から拾う。

    has_file_steps … ファイルを作る手順があるか（無ければ決めごと自体を出さない）
    folder_out     … その手順のどれかが「フォルダにも置く」だったか
    folder_stamp / folder_overwrite … 最初のファイル手順の指定（無ければ 日時あり・残す）
    """
    file_steps = [s for s in steps if s.get("name") in tools.FOLDER_TOOLS]
    first = next((s.get("arguments") or {} for s in file_steps
                  if (s.get("arguments") or {}).get("save_to_folder")), None)
    return {"has_file_steps": bool(file_steps),
            "folder_out": first is not None,
            "folder_stamp": (first or {}).get("folder_stamp") is not False,
            "folder_overwrite": bool((first or {}).get("folder_overwrite"))}


#: set_at … 定期実行を登録した（並びを数え直した）時刻。まだ一度も動いていないロボットの次回はここから数える
_SCHEDULE_KEYS = ("kind", "hours", "time", "weekday", "day", "nth",
                  "start_at", "set_at", "enabled", "values", "last_run", "last_status", "last_message")
#: 定期実行の型。画面のプルダウンはこの順で出す
ROBOT_SCHEDULE_KINDS = {
    "manual": "手動のみ",
    "hours": "時間ごと",
    "daily": "毎日",
    "weekly": "毎週",
    "monthly_day": "毎月（日を指定）",
    "monthly_nth": "毎月（第○曜日）",
}
ROBOT_HOURS = (1, 3, 6, 12)                      # 「時間ごと」で選べる間隔
ROBOT_WEEKDAYS = ("月", "火", "水", "木", "金", "土", "日")
ROBOT_NTH = {1: "第1", 2: "第2", 3: "第3", 4: "第4", 5: "最終"}
#: それぞれの型の「最短でどれだけ空くか」（分）。管理者の最低間隔と比べるのに使う
_KIND_GAP = {"manual": 0, "daily": 1440, "weekly": 10080, "monthly_day": 40320, "monthly_nth": 40320}


def _robot_sched_vocab() -> dict:
    """画面のプルダウンに出す語彙（定期実行のしかた）。"""
    return {"kinds": ROBOT_SCHEDULE_KINDS, "hours": list(ROBOT_HOURS),
            "weekdays": list(ROBOT_WEEKDAYS), "nth": {str(k): v for k, v in ROBOT_NTH.items()}}


def _robot_hhmm(text, default="08:00") -> str:
    """'8:0' や '08:00' を 'HH:MM' に整える。おかしければ既定。"""
    m = re.fullmatch(r"\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*", str(text or ""))
    if not m:
        return default
    h, mi = int(m.group(1)), int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return default
    return f"{h:02d}:{mi:02d}"


def _robot_schedule_gap(sch: dict) -> int:
    """この設定で、実行と実行のあいだが最短で何分空くか（管理者の最低間隔と比べる用）。"""
    if sch.get("kind") == "hours":
        return int(sch.get("hours") or 1) * 60
    return _KIND_GAP.get(sch.get("kind"), 0)
#: create_app が入れる Flask アプリ。定期実行のスレッドは要求の外なので、これで要求の文脈を作って動かす
_flask_app = None


def _robot_schedule_norm(robot: dict) -> dict:
    """保存されている定期実行の設定を、欠けを埋めた形で返す（無ければ「手動のみ」）。

    この機能の最初の形（interval_minutes だけ）で保存されたものも読めるようにしてある。
    """
    sch = robot.get("schedule") if isinstance(robot.get("schedule"), dict) else {}
    kind = str(sch.get("kind") or "")
    if kind not in ROBOT_SCHEDULE_KINDS:
        kind = _robot_kind_from_minutes(sch)          # 古い保存からの読み替え
    try:
        hours = int(sch.get("hours") or 0)
    except (TypeError, ValueError):
        hours = 0
    if hours not in ROBOT_HOURS:
        hours = 1
    try:
        weekday = int(sch.get("weekday"))
    except (TypeError, ValueError):
        weekday = 0
    weekday = weekday if 0 <= weekday <= 6 else 0
    try:
        day = int(sch.get("day") or 1)
    except (TypeError, ValueError):
        day = 1
    day = max(1, min(day, 31))
    try:
        nth = int(sch.get("nth") or 1)
    except (TypeError, ValueError):
        nth = 1
    nth = nth if nth in ROBOT_NTH else 1
    values = sch.get("values") if isinstance(sch.get("values"), dict) else {}
    out = {"kind": kind, "hours": hours, "time": _robot_hhmm(sch.get("time")),
           "weekday": weekday, "day": day, "nth": nth,
           "start_at": str(sch.get("start_at") or ""),
           "set_at": str(sch.get("set_at") or ""),
           "enabled": sch.get("enabled") is not False,
           "values": {str(k): str(v) for k, v in values.items()},
           "last_run": str(sch.get("last_run") or ""),
           "last_status": str(sch.get("last_status") or ""),
           "last_message": str(sch.get("last_message") or "")}
    out["interval_minutes"] = _robot_schedule_gap(out)     # 昔の画面・最低間隔の判定と比べるため
    out["interval_label"] = _robot_schedule_label(out)
    return out


def _robot_kind_from_minutes(sch: dict) -> str:
    """古い保存（interval_minutes）を新しい型に読み替える。"""
    try:
        minutes = int(sch.get("interval_minutes") or 0)
    except (TypeError, ValueError):
        return "manual"
    if minutes <= 0:
        return "manual"
    if minutes >= 10080:
        return "weekly"
    if minutes >= 1440:
        return "daily"
    return "hours"


def _robot_schedule_label(sch: dict) -> str:
    """設定を一言で（画面とメールに出す）。"""
    kind = sch["kind"]
    if kind == "manual":
        return "手動のみ"
    if kind == "hours":
        return f"{sch['hours']}時間ごと"
    if kind == "daily":
        return f"毎日 {sch['time']}"
    if kind == "weekly":
        return f"毎週{ROBOT_WEEKDAYS[sch['weekday']]}曜日 {sch['time']}"
    if kind == "monthly_day":
        return f"毎月{sch['day']}日 {sch['time']}"
    return f"毎月{ROBOT_NTH[sch['nth']]}{ROBOT_WEEKDAYS[sch['weekday']]}曜日 {sch['time']}"


def _robot_nth_weekday(year: int, month: int, weekday: int, nth: int):
    """その月の第N○曜日（nth=5 は最終）。無ければ None。"""
    import calendar
    days = [d for d in range(1, calendar.monthrange(year, month)[1] + 1)
            if datetime(year, month, d).weekday() == weekday]
    if not days:
        return None
    if nth >= 5:
        return days[-1]
    return days[nth - 1] if len(days) >= nth else None


def _robot_next_occurrence(sch: dict, after: datetime, start: datetime):
    """この設定で「after より後」の最初の実行時刻。開始日時より前には動かさない。"""
    import calendar
    from datetime import timedelta
    kind = sch["kind"]
    if after < start:                      # 開始前は、開始日時から数える
        after = start - timedelta(microseconds=1)
    if kind == "hours":
        step = timedelta(hours=int(sch["hours"]))
        if after < start:
            return start
        return start + step * (int((after - start) / step) + 1)
    hh, mm = (int(x) for x in sch["time"].split(":"))
    if kind == "daily":
        cand = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return cand if cand > after else cand + timedelta(days=1)
    if kind == "weekly":
        cand = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
        cand += timedelta(days=(int(sch["weekday"]) - cand.weekday()) % 7)
        return cand if cand > after else cand + timedelta(days=7)
    # 毎月（日を指定／第N曜日）。その月に無い日（2月30日など）は、その月の最終日に寄せる
    y, m = after.year, after.month
    for _ in range(14):
        last_day = calendar.monthrange(y, m)[1]
        if kind == "monthly_day":
            d = min(int(sch["day"]), last_day)
        else:
            d = _robot_nth_weekday(y, m, int(sch["weekday"]), int(sch["nth"]))
        if d:
            cand = datetime(y, m, d, hh, mm)
            if cand > after:
                return cand
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return None


def robot_next_scheduled(robot: dict, now: datetime | None = None):
    """定期実行の次の時刻（datetime）。手動のみ・止めているなら None。

    決めた時刻の並び（毎日8:00、毎週火曜9:00…）を守る。手動で動かしても並びはずれない。
    まだ一度も動いていなければ、定期実行を登録した時刻（set_at）より後の最初の時刻
    （開始日時が未来ならその時刻）。この時刻は「いま」によって動かないので、過ぎたら次の周回で動く。
    サーバが止まっていて何回か過ぎていたら、次の周回で1回だけ動く。

    2026-11-12 まで、まだ一度も動いていないときは「いまより後の最初の時刻」を返していた。周回のたびに
    「いま」が進むので、時刻を過ぎた瞬間に次回が先へずれ、新しく登録したロボットが永久に動かなかった
    （検証は前回の実行時刻を手で過去にしてから動かしていたので、この経路を通っていなかった）。
    """
    sch = _robot_schedule_norm(robot)
    if sch["kind"] == "manual" or not sch["enabled"]:
        return None
    from datetime import timedelta
    now = now or datetime.now()
    set_at = parse_dt(sch["set_at"])
    # 開始日時が空なら、定期実行を登録した時刻から（画面の説明「空なら登録した時刻から」のとおり）。
    # 登録した時刻を持たない古い保存は、ロボットを作った時刻から
    start = parse_dt(sch["start_at"]) or set_at or parse_dt(robot.get("created_at")) or now
    last = parse_dt(sch["last_run"])
    if last is None:
        # まだ動いていない。登録した時刻より後の最初の回（開始日時が先なら、開始日時ちょうどの回から）。
        # 登録した時刻を持たない古い保存は、開始日時（無ければ作った時刻）からの最初の回。
        # どちらも過ぎていれば、次の周回で1回だけ動く
        after = start - timedelta(microseconds=1)
        if set_at is not None and set_at > after:
            after = set_at
        return _robot_next_occurrence(sch, after, start)
    if last < start:
        # 開始前に動いていた（開始日時を後ろにずらした）→ 開始日時ちょうどの回を待つ
        return _robot_next_occurrence(sch, start - timedelta(microseconds=1), start)
    return _robot_next_occurrence(sch, last, start)


def _robot_schedule_from_body(body: dict, robot: dict, settings: dict) -> dict:
    """画面から来た定期実行の設定を検査して、保存する形にする。ValueError は画面にそのまま出す。

    間隔は定期取り込みと同じ一覧から。管理者が決めた最低間隔より短くはできない。
    穴の値は定期実行のたびに使うもの（空なら登録時の値）。間隔や開始を変えたら刻みは数え直す。
    """
    raw = body.get("schedule")
    if not isinstance(raw, dict):
        raise ValueError("定期実行の設定の形が正しくありません。")
    cur = _robot_schedule_norm(robot)
    kind = str(raw.get("kind") or "")
    if not kind and "interval_minutes" in raw:
        # この機能の最初の形（分の間隔）。知っている値だけ読み替える
        legacy = {0: ("manual", 1), 60: ("hours", 1), 180: ("hours", 3), 360: ("hours", 6),
                  720: ("hours", 12), 1440: ("daily", 1), 10080: ("weekly", 1)}
        try:
            minutes = int(raw.get("interval_minutes") or 0)
        except (TypeError, ValueError):
            raise ValueError("定期実行の間隔が正しくありません。")
        if minutes not in legacy:
            raise ValueError("定期実行のしかたは一覧から選んでください。")
        kind, raw = legacy[minutes][0], {**raw, "hours": legacy[minutes][1]}
    kind = kind or cur["kind"]
    if kind not in ROBOT_SCHEDULE_KINDS:
        raise ValueError("定期実行のしかたは一覧から選んでください。")
    want = {"kind": kind,
            "hours": raw.get("hours", cur["hours"]),
            "time": _robot_hhmm(raw.get("time", cur["time"])),
            "weekday": raw.get("weekday", cur["weekday"]),
            "day": raw.get("day", cur["day"]),
            "nth": raw.get("nth", cur["nth"])}
    try:
        want["hours"] = int(want["hours"] or 1)
        want["weekday"] = int(want["weekday"] or 0)
        want["day"] = int(want["day"] or 1)
        want["nth"] = int(want["nth"] or 1)
    except (TypeError, ValueError):
        raise ValueError("定期実行の設定に数でない値が入っています。")
    if kind == "hours" and want["hours"] not in ROBOT_HOURS:
        raise ValueError(f"「時間ごと」で選べるのは {'、'.join(str(h) + '時間' for h in ROBOT_HOURS)} です。")
    if kind in ("weekly", "monthly_nth") and not (0 <= want["weekday"] <= 6):
        raise ValueError("曜日の指定が正しくありません。")
    if kind == "monthly_day" and not (1 <= want["day"] <= 31):
        raise ValueError("日にちは 1〜31 で指定してください（無い月は月末に寄せます）。")
    if kind == "monthly_nth" and want["nth"] not in ROBOT_NTH:
        raise ValueError("第○曜日の指定が正しくありません。")
    gap = _robot_schedule_gap(want)
    floor_min = float(settings.get("min_interval_hours") or 0) * 60
    # 最低間隔は「しかたを変えるとき」だけ見る。止める・穴の値を直すだけなら、いまのまま通す
    changed_kind = (kind != cur["kind"] or want["hours"] != cur["hours"])
    if changed_kind and gap > 0 and floor_min > 0 and gap < floor_min:
        raise ValueError("定期実行の間隔は、管理者が決めた最低間隔"
                         f"（{_hours_label(settings['min_interval_hours'])}）より短くはできません。")
    # 空で送られてきても、いまの開始日時は消さない（欄を消しただけで刻みが動かないように）。
    # 登録のときは cur が空なので、そのまま「登録した時刻から」になる（下で残す set_at から数える）。
    start_raw = raw.get("start_at") or cur["start_at"]
    start_at = ""
    if str(start_raw or "").strip():
        dt = parse_dt(start_raw)
        if dt is None:
            raise ValueError("開始日時の形式が正しくありません（例: 2026-09-14T08:00）。")
        if dt.tzinfo is not None:
            raise ValueError("開始日時に時差（+09:00 など）は付けられません。")
        start_at = dt.isoformat(timespec="minutes")
    values = raw.get("values") if isinstance(raw.get("values"), dict) else cur["values"]
    vals = {}
    for h in robot.get("holes") or []:
        v = str(values.get(h["key"], "")).strip() or str(h.get("sample") or "")
        if h.get("kind") == "number":
            v = unicodedata.normalize("NFKC", v)
            if not _ROBOT_NUMBER.fullmatch(v):
                raise ValueError(f"穴「{h.get('label')}」は数値で入力してください（入力: {v}）。")
        vals[h["key"]] = v
    enabled = raw.get("enabled", cur["enabled"])
    out = {**want, "start_at": start_at,
           "enabled": True if enabled is None else bool(enabled), "values": vals}
    same = all(out[k] == cur[k] for k in ("kind", "hours", "time", "weekday", "day", "nth"))
    if not same or start_at != cur["start_at"]:
        # 並びを数え直す。数え直しの起点（登録した時刻）を残す。残さないと、まだ一度も動いていない
        # ロボットの次回を「いま」から数えることになり、時刻を過ぎるたびに次回が先へずれて永久に動かない
        out.update({"last_run": "", "last_status": "", "last_message": "", "set_at": chats.now()})
    else:
        out.update({k: cur[k] for k in ("last_run", "last_status", "last_message", "set_at")})
    return out


def _robot_send_mails(chat: dict, user) -> tuple[int, str]:
    """この実行で作ったメールの下書きを、そのまま送る（「実行のたびにメールを送る」を選んだロボットだけ）。

    宛先の許可・件数の上限・試送モードは、画面の「送信」ボタンと同じ検査（mailer.send）を通る。
    戻り値は (送った数, 一言)。送れなかった下書きは理由を会話に残す。
    """
    sent, checked, notes = 0, 0, []
    for item in list(chat.get("render_log") or []):
        if item.get("kind") != "mail_draft" or item.get("sent_at"):
            continue
        draft = item.get("draft") or {}
        errors = (item.get("preview") or {}).get("errors") or []
        if errors:
            notes.append("メールは送れません: " + " / ".join(str(e) for e in errors)[:200])
            continue
        files, missing = _attachments_for(chat, draft.get("attach_filenames"))
        if missing:
            notes.append(f"添付が見つからないので送りません: {', '.join(missing)}")
            continue
        draft["from_user"], draft["from_user_name"] = user.username, getattr(user, "display_name", "")
        try:
            record = mailer.send(draft, files, user=user.username)
        except mailer.MailError as e:
            notes.append(f"メールを送れませんでした: {e}")
            continue
        except Exception as e:
            notes.append(f"メールの送信に失敗しました: {e}")
            continue
        if record.get("dry_run"):
            checked += 1                       # 試送モード: 送っていない。手で送れるようにボタンは残す
        else:
            item["sent_at"] = record["at"]
            sent += 1
        chat["render_log"].append({
            "role": "assistant", "kind": "text",
            "content": ("📤 " + record["message"]
                        + f"（件名: {record['subject']} / 宛先: {', '.join(record['to'])}"
                        + (f" / 添付: {', '.join(record['attachments'])}" if record["attachments"] else "")
                        + "）")})
    if notes:
        chat["render_log"].append({"role": "assistant", "kind": "error", "message": " ".join(notes)})
    if sent or checked or notes:
        _persist(chat)
    words = ([f"メール {sent} 件を送信。"] if sent else []) + \
        ([f"メール {checked} 件を確認（テスト送信モード・未送信）。"] if checked else []) + notes
    return sent, " ".join(words).strip()


ROBOT_HISTORY_MAX = 20            # 1つのロボットに残す実行履歴の件数


def _robot_notify_check(addresses) -> list[str]:
    """失敗を知らせる宛先。メール設定で許可されたアドレスだけ通す。ValueError は画面に出す。"""
    out = []
    if isinstance(addresses, str):
        addresses = [a for a in re.split(r"[,;\s]+", addresses) if a]
    for a in (addresses or [])[:10]:
        addr = str(a or "").strip()
        if not addr:
            continue
        if not mailer.EMAIL_RE.match(addr):
            raise ValueError(f"メールアドレスの形が正しくありません: {addr}")
        if not mailer.settings().allows(addr):
            raise ValueError(f"{addr} は送信が許可されていません。"
                             "管理者が「メール設定」で許可したアドレス・ドメインだけを指定できます。")
        if addr not in out:
            out.append(addr)
    return out


def _robot_notify_failure(user, robot: dict, message: str) -> str:
    """定期実行が失敗したことを、本人が決めた宛先に知らせる。戻り値は結果の一言（空なら何もしていない）。"""
    to = list(robot.get("notify_to") or [])
    if not to:
        return ""
    name = robot.get("name") or "（無題）"
    body = (f"マイロボット「{name}」の定期実行が失敗しました。\n\n"
            f"日時: {chats.now().replace('T', ' ')}\n"
            f"利用者: {getattr(user, 'display_name', '') or user.username}\n"
            f"内容: {message}\n\n"
            "マイロボットの画面を開き、そのロボットの「実行履歴」で前後の記録を確認してください。"
            "表の名前が変わった・元のデータが取れないなど、直せる原因が書かれていることがあります。")
    draft = {"to": to, "subject": f"[{config.APP_TITLE}] マイロボット「{name}」の定期実行が失敗しました",
             "body": body, "from_user": user.username,
             "from_user_name": getattr(user, "display_name", "")}
    try:
        record = mailer.send(draft, [], user=user.username)
    except mailer.MailError as e:
        return f"失敗の通知メールを送れませんでした: {e}"
    except Exception as e:
        return f"失敗の通知メールの送信でエラー: {e}"
    return ("失敗の通知メールを送りました。" if not record.get("dry_run")
            else "失敗の通知メールは、テスト送信モードのため送っていません。")


def _robot_failed(user, robot: dict, message: str, source: str) -> str:
    """定期実行が動かせなかった／落ちたときの後始末。知らせを送り、結果を書き戻す。"""
    if source == "schedule":
        note = _robot_notify_failure(user, robot, message)
        if note:
            message = f"{message} {note}"
    _robot_write_back(user, robot["id"], False, message, source)
    return message


def _robot_write_back(user, rid: str, ok: bool, message: str, source: str, started: str = "") -> None:
    """実行結果をロボットに書き戻す。定期実行なら定期実行の欄にも（次の刻みの起点になる）。

    実行履歴（いつ・手動か定期か・成否・一言・結果の会話）も、ここで1件足す。
    不具合が起きたとき、まずここを見れば「いつから・何が起きているか」が分かる。
    """
    with _robots_lock:
        saved = robot_get(user, rid)
        if saved is None:                     # 実行中に別のタブで削除された。書くと消したはずのものが戻る
            return
        now = chats.now()
        saved.update({"last_run": now, "last_status": "ok" if ok else "error", "last_message": message})
        hist = [h for h in (saved.get("history") or []) if isinstance(h, dict)]
        entry = {"at": now, "source": source, "ok": bool(ok), "message": str(message)[:400],
                 "chat_id": str(saved.get("_last_chat_id") or "")}
        if started:
            entry["started"] = started      # 始めた時刻（at は終わった時刻）。次の回の「前回の実行」の起点
        hist.append(entry)
        saved["history"] = hist[-ROBOT_HISTORY_MAX:]
        saved.pop("_last_chat_id", None)
        if source == "schedule":
            sch = _robot_schedule_norm(saved)
            sch.update({"last_status": "ok" if ok else "error", "last_message": message})
            sch["last_run"] = sch["last_run"] or now      # 始めるときに押さえた時刻を残す
            saved["schedule"] = {k: sch[k] for k in _SCHEDULE_KEYS}
        try:
            robot_save(user, saved, touch=False)      # 実行では「更新」を動かさない
        except Exception as e:
            # 書き戻せなくても、実行そのものは終わっている（メールも出ている）。
            # ここで例外を上げると「失敗しました」になってしまうので、
            # 記録が残らなかったことだけをログに出す。Windowsでは同時に読まれて
            # いるファイルの置き換えが OSError になることがある
            print(f"[robot] 実行結果を書き戻せませんでした（実行そのものは終わっています）: {e}")


def _robots_reconcile_stuck() -> int:
    """前回、実行の途中でアプリが止まって「実行中…」のまま残った定期実行を「中断」に直す。

    _robot_claim は動かす直前に「実行中…」の印を付ける。そのあとアプリが落ちる
    （再起動・停電）と、書き戻す人がいないまま印が残り、画面ではずっと「実行中…」に
    見える。スケジューラが立ち上がるときに一度だけ見て、残っていれば「中断」として
    実行履歴に1件足す（その回は動かし直さない。ファイルやメールが二重になるため）。
    """
    root = config.USER_META_DIR
    if not root.exists():
        return 0
    n = 0
    msg = "前回、実行の途中でアプリが止まりました（この回は中断。次の予定から動きます）。"
    with _robots_lock:
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            p = d / "robots.json"
            if not p.exists():
                continue
            data = _read_json(p)
            if not isinstance(data, dict) or not isinstance(data.get("robots"), list):
                continue                       # 読めないファイルには書かない
            changed = False
            for r in data["robots"]:
                sch = r.get("schedule") if isinstance(r, dict) else None
                if not isinstance(sch, dict) or sch.get("last_status") != "running":
                    continue
                sch["last_status"] = "error"
                sch["last_message"] = msg
                hist = [h for h in (r.get("history") or []) if isinstance(h, dict)]
                hist.append({"at": chats.now(), "source": "schedule", "ok": False,
                             "message": msg, "chat_id": ""})
                r["history"] = hist[-ROBOT_HISTORY_MAX:]
                changed = True
                n += 1
            if changed:
                _write_json(p, data)
    return n


def _robot_claim(user, rid: str, now: datetime | None = None):
    """定期実行を始める直前に、登録を読み直して「いま動かす」と印を付ける。

    戻り値は動かすロボット（止められた・消された・時刻がまだなら None）。
    先に刻みを押さえるのは、実行の途中でアプリが落ちたときに、次の起動で
    もう一度動いてファイルやメールが二重になるのを防ぐため（1回抜けるほうが安全）。
    now … 「時刻が来たか」を決める基準の時刻。run_scheduled_robots(now) と同じものを使う
    （ここだけ実時刻で見ると、基準の時刻を渡して回したときに、来たはずの回を断ってしまう）。
    """
    now = now or datetime.now()
    with _robots_lock:
        fresh = robot_get(user, rid)
        if fresh is None:
            return None
        nxt = robot_next_scheduled(fresh, now)
        if nxt is None or nxt > now:
            return None                        # 管理者が止めた・本人が設定を変えた
        sch = _robot_schedule_norm(fresh)
        sch.update({"last_run": chats.now(), "last_status": "running", "last_message": "実行中…"})
        fresh["schedule"] = {k: sch[k] for k in _SCHEDULE_KEYS}
        try:
            robot_save(user, fresh, check_dup=False, touch=False)   # 実行の印。「更新」は動かさない
        except ValueError as e:
            print(f"[robot] 定期実行の印を書けませんでした: {e}")
            return None
        return fresh


def _robot_execute(user, robot: dict, values: dict, *, source: str = "manual"):
    """1回の実行（手動・定期の共通部分）。二重実行の見張り → 手順の実行 → メールの自動送信 → 書き戻し。

    戻り値は (会話, 成否, 一言)。二重実行で断ったときは会話が None。
    """
    key = (getattr(user, "safe_key", None) or user.username, robot["id"])
    with _robots_lock:
        if key in _robots_running:
            return None, False, "このマイロボットはいま実行中です。終わってから押してください。"
        _robots_running.add(key)
    try:
        started = chats.now()               # 実行履歴に残し、次の回の「前回の実行」の起点にする
        chat, ok, message = _robot_run(robot, values)
        if ok and robot.get("mail_auto"):
            _sent, mail_msg = _robot_send_mails(chat, user)
            if mail_msg:
                message = f"{message} {mail_msg}"
        if not ok and source == "schedule":
            note = _robot_notify_failure(user, robot, message)
            if note:
                message = f"{message} {note}"
        with _robots_lock:                    # 履歴に「結果の会話」を残すため、書き戻しの直前に渡す
            saved = robot_get(user, robot["id"])
            if saved is not None:
                saved["_last_chat_id"] = chat.get("id") or ""
                try:
                    robot_save(user, saved, check_dup=False, touch=False)
                except ValueError:
                    pass
        _robot_write_back(user, robot["id"], ok, message, source, started=started)
        return chat, ok, message
    finally:
        with _robots_lock:
            _robots_running.discard(key)


#: 管理者の試運転の連打止め {(管理者, ロボットid): 前回の時刻}。利用者の「いま試す」とは別勘定
_robot_admin_tests: dict = {}


def _robot_admin_test(admin, owner_dir: str, robot: dict, mail_to: list[str]):
    """他の利用者のロボットを、管理者の名前で1回動かす（負荷とデータの確認用）。

    結果の会話は管理者のマイエージェントに入る。メールは全部 mail_to へ（件名に [試運転]）。
    利用者の robots.json には何も書かない（履歴・前回の実行・定期実行の予定を動かさない）。
    戻り値は (会話, 成否, 一言)。二重実行・連打で断ったときは会話が None。
    """
    from datetime import timedelta
    key = (getattr(admin, "safe_key", None) or admin.username, "test:" + str(robot["id"]))
    with _robots_lock:
        last = _robot_admin_tests.get(key)
        if last and last + timedelta(minutes=ROBOT_TRY_GAP_MINUTES) > datetime.now():
            nxt = last + timedelta(minutes=ROBOT_TRY_GAP_MINUTES)
            return None, False, f"続けて押しています。次に試せるのは {nxt:%H:%M} 以降です（{ROBOT_TRY_GAP_MINUTES} 分あけてください）。"
        if key in _robots_running:
            return None, False, "このロボットの試運転はいま動いています。終わってから押してください。"
        _robots_running.add(key)
        _robot_admin_tests[key] = datetime.now()
    try:
        chat, ok, message = _robot_run(robot, _robot_current_values(robot),
                                       test={"mail_to": list(mail_to), "owner": owner_dir})
        if ok and mail_to and any(s.get("name") == "compose_email" for s in robot.get("steps") or []):
            _sent, mail_msg = _robot_send_mails(chat, admin)      # 宛先は管理者自身なので、自動送信の設定に関係なく送る
            if mail_msg:
                message = f"{message} {mail_msg}"
        return chat, ok, message
    finally:
        with _robots_lock:
            _robots_running.discard(key)


def _owner_snapshot(user) -> dict:
    """定期実行で名乗るための本人の写し。権限は登録・変更した時点のもの。"""
    return {"username": user.username, "display_name": getattr(user, "display_name", "") or "",
            "groups": list(getattr(user, "groups", None) or []), "is_admin": bool(getattr(user, "is_admin", False))}


def _robot_owner(dir_name: str, robot: dict):
    """定期実行で名乗る利用者。名前は登録時の写し、権限は「いまの権限」。

    権限まで写しのままだと、管理者から外れた人のロボットが管理者向けの道具を
    使い続ける（本人はもう画面から使えないのに、定期実行だけ通ってしまう）。
    動かす直前に auth へ引き直す。外部の認証APIはパスワード無しで引けないので、
    その構成では写しのまま動かす（それ以外に確かめる術が無い）。
    """
    o = robot.get("owner") if isinstance(robot.get("owner"), dict) else {}
    username = str(o.get("username") or dir_name)
    groups = list(o.get("groups") or [])
    is_admin = bool(o.get("is_admin"))
    now = auth.groups_now(username)
    if now is not None:
        groups = now
        is_admin = auth.AUTH_ADMIN_GROUP in now
    return auth.User(username=username,
                     display_name=str(o.get("display_name") or ""),
                     groups=groups, is_admin=is_admin)


def robots_due(now: datetime | None = None) -> list[tuple]:
    """時刻が来た定期実行のロボット [(利用者, ロボット)]。全利用者のファイルを見る。"""
    now = now or datetime.now()
    out = []
    try:
        dirs = [d for d in config.USER_META_DIR.iterdir() if d.is_dir()]
    except OSError:
        return out
    floor_min = float(robot_settings().get("min_interval_hours") or 0) * 60
    for d in sorted(dirs):
        p = d / "robots.json"
        if not p.exists():
            continue
        data = _read_json(p)
        for r in ((data.get("robots") if isinstance(data, dict) else None) or []):
            if not isinstance(r, dict) or not r.get("id"):
                continue
            sch = _robot_schedule_norm(r)
            if floor_min > 0 and 0 < sch["interval_minutes"] < floor_min:
                continue                      # 管理者が後から最低間隔を上げた。短い設定はそのまま止まる（画面に出る）
            try:
                nxt = robot_next_scheduled(r, now)
            except (TypeError, ValueError):
                continue                      # 壊れた日時のロボット1つで、全員の定期実行を止めない
            if nxt is not None and nxt <= now:
                out.append((_robot_owner(d.name, r), r))
    return out


def _run_scheduled_robot(app, user, robot: dict, now: datetime | None = None) -> dict | None:
    """時刻が来たロボットを1つ、本人の名前で動かす（1周の中の1本。並列でも1本ずつはここを通る）。

    戻り値は画面とログに出す記録。直前に止められた・消された・時刻が変わったときは None。
    """
    robot = _robot_claim(user, robot["id"], now)
    if robot is None:                 # 直前に止められた・消された・時刻が変わった
        return None
    # 権限は _robot_owner が実行のたびに引き直している。ここではもう一段、
    # 「本人がまだ居るか」を確かめる。居なくなった人（消された・退職した）の
    # ロボットが動き続けると、誰の代わりの処理なのか説明できず、自動送信も止まらない。
    # ただし設定（定期実行の予定）は消さず、この回を見送るだけにする。
    # 利用者の一覧が一時的に不完全だっただけで予定まで消すと、直したあとに
    # 本人が全部つけ直すことになる（知らせのメールも送らない。宛先が居ないため）。
    # 外部の認証APIでは確かめられないので、その構成では見送らない（None）
    if auth.known_now(user.username) is False:
        message = ("本人のアカウントが見当たらないため、この回は動かしませんでした"
                   "（消された・退職した可能性。予定は残しています）。")
        _robot_write_back(user, robot["id"], False, message, "schedule")
        print(f"[robot] 定期実行を見送りました（{user.username} のアカウントが見当たりません）:"
              f" {robot.get('name')}")
        return {"user": user.username, "name": robot.get("name") or "（無題）",
                "ok": False, "message": message, "at": chats.now()}
    values = _robot_current_values(robot)          # あとで変えられる値は、いまの値で
    ok, message = False, ""
    try:
        with app.test_request_context("/robots/scheduled"):
            g.user = user
            missing = _robot_missing_tables(robot)
            if missing:
                message = _robot_failed(
                    user, robot, f"表 {'、'.join(missing)} が見つかりません（改名・削除された可能性）。",
                    "schedule")
            else:
                chat, ok, message = _robot_execute(user, robot, values, source="schedule")
                if chat is None:      # 手で実行中だった。押さえた印のままにせず理由を残す
                    _robot_write_back(user, robot["id"], False, message, "schedule")
    except Exception as e:
        message = f"定期実行でエラー: {e}"
        try:
            message = _robot_failed(user, robot, message, "schedule")
        except Exception as e2:
            # 失敗の後始末（知らせのメールなど）そのものが落ちると、動かす直前に付けた
            # 「実行中…」の印が書き戻されないまま残る。記録だけは必ず残す
            print(f"[robot] 失敗の後始末でもエラー: {e2}")
            try:
                _robot_write_back(user, robot["id"], False,
                                  f"{message}（後始末でもエラー: {e2}）", "schedule")
            except Exception as e3:
                print(f"[robot] 実行結果を書き戻せませんでした: {e3}")
    print(f"[robot] 定期実行 {'OK' if ok else 'NG'} 「{robot.get('name')}」（{user.username}）: {message[:120]}")
    return {"user": user.username, "name": robot.get("name") or "（無題）", "ok": ok,
            "message": message, "at": chats.now()}


def run_scheduled_robots(now: datetime | None = None) -> list[dict]:
    """時刻が来たロボットを、本人の名前で実行する（スケジューラの1周分。テストからも呼べる）。

    要求の外で動くので、Flask の要求の文脈を作って g.user に本人を入れる
    （手順の実行・会話の保存・権限の判断が、画面から押したときと同じ経路を通る）。
    穴の値は定期実行の設定のもの（無ければ登録時の値）。

    管理者の「同時に動かす数」が 2 以上なら、その本数のスレッドで同時に動かす
    （同じ時刻に揃った大勢のロボットを1本ずつ動かすと、最後の人に届くのが数十分遅れるため）。
    1本ごとの実行中の印・robots.json の鍵・会話一覧の鍵は同じものが効くので、同時に動いても壊れない。
    終了の合図が出たら（プロセスの終了処理に入ったときも）、動いている分は最後まで走らせ、
    まだ始めていない分は次回に回す。戻りの並びは時刻が来た順（並列でも変わらない）。
    """
    app = _flask_app
    if app is None:
        return []
    due = robots_due(now)
    if not due:
        return []
    workers = int(robot_settings().get("workers") or 1)

    def one(pair):
        if scheduler.stopping():          # 終了の合図。まだ始めていない分は次回に回す
            return None
        user, robot = pair
        return _run_scheduled_robot(app, user, robot, now)

    if workers <= 1 or len(due) == 1:
        out = [one(p) for p in due]
    else:
        from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
        n = min(workers, len(due))
        out = [None] * len(due)
        running, nxt = {}, 0

        def fill(pool):
            # 空きが出るたびに1本ずつ渡す。全件を先に積むと、終了の合図（やプロセスの終了処理）が
            # 出ても、積んだ分を全部走り切るまで止まれない
            nonlocal nxt
            while nxt < len(due) and len(running) < n and not scheduler.stopping():
                try:
                    fut = pool.submit(one, due[nxt])
                except RuntimeError:           # 終了処理に入った。残りは次回に回す
                    return
                running[fut] = nxt
                nxt += 1

        with ThreadPoolExecutor(max_workers=n, thread_name_prefix="aiagent-robot-worker") as pool:
            fill(pool)
            while running:
                finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
                for fut in finished:
                    i = running.pop(fut)
                    try:
                        out[i] = fut.result()
                    except Exception as e:     # 1本の想定外で、他の本の記録を失わない
                        print(f"[robot] 定期実行で想定外のエラー（続行）: {e}")
                fill(pool)
    return [r for r in out if r]


#: 目的の文で日付の前に付く、実行日から見た言い方（「今月（2026年11月）」の「今月」）。扱いを変えたら一緒に言い換える
_ROBOT_REL_WORDS = ("今月", "先月", "前月", "来月", "今日", "本日", "前日", "昨日", "今週", "先週", "今年度", "前年度",
                    "今年", "昨年", "前年", "今四半期", "前四半期")
#: 「このロボットがすること」で行にしない下ごしらえの手順（宛先を探す・自分が誰か）。値の鍵だけ次の行に付ける
_ROBOT_DOES_HIDDEN = {"find_mail_recipients", "who_am_i"}
#: できあがるものの呼び名（グラフはグラフの種類から作る）
_ROBOT_DOES_OUT = {"run_sql_query": "表", "pivot_table": "クロス集計表", "export_excel": "Excel", "export_csv": "CSV",
                   "export_text": "テキスト", "export_pptx": "PowerPoint", "export_docx": "Word",
                   "build_report": "レポート", "compose_email": "メール", "show_er_diagram": "ER図",
                   "plot_dual_axis": "2軸グラフ", "plot_kpi": "指標"}
#: グラフの種類を書いていないグラフの手順の呼び名
_ROBOT_PLOT_DEFAULT = {"plot_trend": "折れ線グラフ", "plot_comparison": "棒グラフ", "plot_composition": "円グラフ",
                       "plot_distribution": "ヒストグラム", "plot_relationship": "散布図"}
#: 「◯◯グラフ」より自然な呼び名があるグラフの種類
_ROBOT_CHART_NAMES = {"scatter": "散布図", "scatter3d": "3D散布図", "box": "箱ひげ図", "violin": "バイオリン図",
                      "strip": "ストリップ図", "network": "ネットワーク図", "sankey": "サンキー図"}


def _robot_chart_label(chart_type: str) -> str:
    """グラフの種類の呼び名（line → 折れ線グラフ、hbar → 横棒グラフ）。知らない種類は「グラフ」。"""
    if chart_type in _ROBOT_CHART_NAMES:
        return _ROBOT_CHART_NAMES[chart_type]
    spec = charts.CHART_SPECS.get(chart_type)
    if not spec:
        return "グラフ"
    name = spec[0].split("。")[0]
    done = re.search(r"(図|行列|グラム|マップ|チャート|プロット|足|曲線|ゲージ|大写し|ピラミッド|グラフ)$", name)
    return name if done else name + "グラフ"


def _robot_out_label(s: dict) -> str:
    """手順でできあがるものの呼び名（表・折れ線グラフ・Excel・メール…）。"""
    name = str(s.get("name") or "")
    if name in _ROBOT_DOES_OUT:
        return _ROBOT_DOES_OUT[name]
    if name.startswith("plot_"):
        ct = str((s.get("arguments") or {}).get("chart_type") or "")
        return _robot_chart_label(ct) if ct else _ROBOT_PLOT_DEFAULT.get(name, "グラフ")
    return re.sub(r"\s*[（(][^）)]*[）)]", "", TOOL_LABELS.get(name, name)).strip() or name


def _robot_arg_strings(v) -> list[str]:
    """引数の中の文字を全部（前の手順の結果を指す result_id を探すため）。"""
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        v = list(v.values())
    if isinstance(v, list):
        return [x for item in v for x in _robot_arg_strings(item)]
    return []


def _robot_step_rows(steps: list) -> list:
    """手順ごとの、カードの「このロボットがすること」の行の番号（0 始まり。行にならない手順は None）。

    前の手順の結果を指す手順が1つの行の結果だけを指していれば、その行に入る（SQL → グラフ・Excel・メール）。
    2つ以上の行を指す手順（3つの表をまとめる Excel）と、何も指さない手順は新しい行。
    行にしない下ごしらえの手順（宛先を探す・自分が誰か）は、次の行に入る（最後に余れば最後の行）。
    行の組み立て（_robot_does）と、行を飛ばす設定（_robot_set_rows_off）が同じ分け方を使う。
    """
    out: list = [None] * len(steps)
    row_of: dict = {}                       # result_id → 行の番号
    pending: list[int] = []                 # 行にしない手順（次の行に入れる）
    n = 0
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            continue
        if str(s.get("name") or "") in _ROBOT_DOES_HIDDEN:
            pending.append(i)
            continue
        refs = {row_of[x] for x in _robot_arg_strings(s.get("arguments") or {}) if x in row_of}
        if len(refs) == 1:
            idx = refs.pop()
        else:
            idx, n = n, n + 1
        for j in pending + [i]:
            out[j] = idx
        pending = []
        for rid in _as_ids(s.get("produced")):
            row_of[rid] = idx
    if n:
        for j in pending:
            out[j] = n - 1
    return out


def _robot_set_rows_off(robot: dict, rows_off) -> None:
    """カードでチェックを外した行（rows_off＝行の番号の一覧。0 始まり）を、実行のときに飛ばす設定にする。

    飛ばす行の手順に off の印を付けるだけで、手順そのものは残す（チェックを戻せば、また動く）。
    ValueError は画面にそのまま出す。
    """
    steps = robot.get("steps") or []
    step_rows = _robot_step_rows(steps)
    n_rows = max((x for x in step_rows if x is not None), default=-1) + 1
    if not isinstance(rows_off, list) or any(isinstance(x, bool) or not isinstance(x, int) for x in rows_off):
        raise ValueError("飛ばす行の指定が正しくありません。")
    off = set(rows_off)
    if any(x < 0 or x >= n_rows for x in off):
        raise ValueError("飛ばす行が見つかりません。画面を開き直してください。")
    if off and len(off) >= n_rows:
        raise ValueError("すべての行を飛ばすことはできません。動かす行を1つは残してください。")
    # 飛ばす行が取るデータを、動かす行が使っていないか（使っていると、実行のときに必ず止まる）。
    # 登録のときの「外した質問で取ったデータを使っています」と同じ決まり
    made: dict = {}                         # 飛ばす行が作る result_id → その行
    for i, s in enumerate(steps):
        if isinstance(s, dict) and step_rows[i] in off:
            for rid in _as_ids(s.get("produced")):
                made[rid] = step_rows[i]
    for i, s in enumerate(steps):
        if not isinstance(s, dict) or step_rows[i] is None or step_rows[i] in off:
            continue
        need = sorted({made[x] for x in _robot_arg_strings(s.get("arguments") or {}) if x in made})
        if need:
            raise ValueError(f"行{step_rows[i] + 1} は、行{need[0] + 1} が取るデータを使っています。"
                             f"行{need[0] + 1} を飛ばすなら、行{step_rows[i] + 1} も飛ばしてください。")
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            continue
        if step_rows[i] in off:
            s["off"] = True
        else:
            s.pop("off", None)


def _robot_off_pattern(robot: dict) -> list[bool]:
    """手順ごとの「飛ばすか」の並び（飛ばす行の設定が変わったかを比べる）。"""
    return [bool(s.get("off")) for s in (robot.get("steps") or []) if isinstance(s, dict)]


def _robot_live_tables(robot: dict) -> list[str]:
    """動かす手順が使う表。飛ばす手順だけが使う表は入れない。

    実行の前の点検（表が消えていないか）と取り込み直しに使う。飛ばす行の表が消えていても、
    残りの行は動かせる（「消えた表を使う行だけ飛ばす」ができる）。
    表の削除の下見・改名の反映は、飛ばす手順も含めた全部の表（robot["tables"]）を見る。
    """
    tables = [str(t) for t in (robot.get("tables") or [])]
    steps = [s for s in (robot.get("steps") or []) if isinstance(s, dict)]
    if not tables or not any(s.get("off") for s in steps):
        return tables
    live = [s for s in steps if not s.get("off")]
    # 登録のときと同じ見方（SQL に名前が出てくる表。自作の道具は、道具の定義の側の SQL）
    known = [{"name": "", "alias": "", "tables": tables}]
    custom_sql = {t.get("name"): str(t.get("sql") or "")
                  for t in custom_tools.collect_everywhere(include_disabled=True)}
    sqls = [sql for s in live for sql in _robot_sqls(s.get("arguments") or {})]
    sqls += [custom_sql[s.get("name")] for s in live if custom_sql.get(s.get("name"))]
    used = {t["table"] for sql in sqls for t in tables_in_sql(sql, known, limit=len(tables) + 1)}
    return [t for t in tables if t in used]


def _robot_does_text(s: dict, fill, fill_dates) -> str:
    """行の文。会話のときに AI が手順ごとに書いた目的（purpose）。無ければ件名・題名・ファイル名・道具名から。"""
    name = str(s.get("name") or "")
    args = s.get("arguments") or {}
    purpose = str(args.get("purpose") or "").strip()
    if purpose:
        return fill_dates(purpose)[:200]
    if name == "compose_email":
        subject = fill(str(args.get("subject") or "")).strip() or "（件名なし）"
        to = args.get("to")
        to = [to] if isinstance(to, str) else [str(a) for a in (to or []) if a]
        dest = f"（宛先 {to[0]}{' ほか' if len(to) > 1 else ''}）" if to else ""
        return f"メール「{subject}」を作る{dest}"
    title = fill(str(args.get("title") or args.get("filename") or "")).strip()
    if title:
        return f"{_robot_out_label(s)}「{title[:80]}」を作る"
    return TOOL_LABELS.get(name, name)


def _robot_does(r: dict, holes: list[dict], cur_vals: dict, now: datetime, prev: datetime | None) -> dict:
    """カードの「このロボットがすること」。AI は呼ばない（文は会話のときに AI が手順ごとに書いた目的）。

    手順を前から見て、前の手順の結果を指す手順が1つの行の結果だけを指していれば、その行の「できあがるもの」に足す
    （SQL → グラフ・Excel・メール）。2つ以上の行を指す手順（3つの表をまとめる Excel）と、何も指さない手順は新しい行。
    {rows: [{text, outputs: [呼び名], keys: [hN・dN（値を先・日付をあと）]}], result: 結果の行き先の一言}
    """
    by_key = {h.get("key"): h for h in holes if h.get("key")}

    def fill(text: str) -> str:              # 件名・題名の {{dN}} は今日ならの値、{{hN}} はいまの値
        def one(m):
            h = by_key.get(m.group(1))
            if h is None:
                return m.group(0)
            if h.get("kind") == "date":
                return _robot_date_text_safe(h, now, prev)
            return str(cur_vals.get(h["key"]) or h.get("sample") or "")
        return _ROBOT_HOLE.sub(one, text)

    # 目的の文にある会話した日の日付（実行日で変わる値の登録時の値）を、いまの値に置き換える。数字だけの年は除く。
    # 「今月（2026年11月）」のように日付の前に実行日から見た言い方があれば、扱いに合わせて言い換える
    # （期間を先月に変えたのに「今月（2026年10月）」と食い違わないように）
    swap: dict = {}
    for h in holes:
        sample = str(h.get("sample") or "")
        if h.get("kind") == "date" and sample and not sample.isdigit() and sample not in swap:
            text = _robot_date_text_safe(h, now, prev)
            if text != "?":
                swap[sample] = (text, "" if str(h.get("mode") or "") in ("", "fixed") else _robot_date_phrase(h))
    swap_re = None
    if swap:
        alts = "|".join(re.escape(x) for x in sorted(swap, key=len, reverse=True))
        words = "|".join(sorted(_ROBOT_REL_WORDS, key=len, reverse=True))
        swap_re = re.compile(f"(?:({words})（)?({alts})(）)?")

    def fill_dates(text: str) -> str:
        def one(m):
            new, phrase = swap[m.group(2)]
            if m.group(1) and m.group(3) and phrase:
                return f"{phrase}（{new}）"
            return (m.group(1) + "（" if m.group(1) else "") + new + (m.group(3) or "")
        return swap_re.sub(one, text) if swap_re else text

    rows: list[dict] = []
    steps = r.get("steps") or []
    step_rows = _robot_step_rows(steps)     # 手順 → 行の番号（行を飛ばす設定と同じ分け方）
    pending: list[str] = []                 # 行にしない手順の値の鍵（次の行に付ける）
    counts = {"表": 0, "グラフ": 0}
    files: list[str] = []
    er = mail = False
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            continue
        name = str(s.get("name") or "")
        args = s.get("arguments") or {}
        keys = [k for k in dict.fromkeys(_ROBOT_HOLE.findall(json.dumps(args, ensure_ascii=False))) if k in by_key]
        live = not s.get("off")             # カードでチェックを外した行の手順は飛ばす（結果の一言にも数えない）
        if live:
            if name in ("run_sql_query", "pivot_table"):
                counts["表"] += 1
            elif name.startswith("plot_"):
                counts["グラフ"] += 1
            er = er or name == "show_er_diagram"
            mail = mail or name == "compose_email"
            if name in tools.FOLDER_TOOLS:
                files.append(_robot_out_label(s))
        if name in _ROBOT_DOES_HIDDEN:
            pending += keys
            continue
        idx = step_rows[i]
        if idx < len(rows):
            rows[idx]["outputs"].append(_robot_out_label(s))
        else:
            rows.append({"text": _robot_does_text(s, fill, fill_dates), "outputs": [], "keys": [],
                         "base": _robot_out_label(s), "live": False})
        row = rows[idx]
        row["live"] = row["live"] or live
        row["keys"] += [k for k in pending + keys if k not in row["keys"]]
        pending = []
    if pending and rows:
        rows[-1]["keys"] += [k for k in pending if k not in rows[-1]["keys"]]
    for row in rows:
        base = row.pop("base")
        row["outputs"] = row["outputs"] or [base]     # 結果からグラフなどを作った行は、その行の「表」を出さない
        row["keys"].sort(key=lambda k: k[0] != "h")   # 値を先、日付をあと（それぞれは出てきた順）
        if not row.pop("live"):
            row["off"] = True                         # この行は飛ばす（カードでチェックを外した）。動かす行には付けない
    made = [f"{k}{n}{'つ' if n < 10 else '個'}" for k, n in counts.items() if n] + (["ER図"] if er else [])
    parts = ["実行するたびに、新しい会話に結果が残ります" + (f"（{'・'.join(made)}）" if made else "")]
    if files:
        kinds = "・".join(dict.fromkeys(files))
        parts.append(f"{kinds}のファイルをフォルダに置きます" if r.get("folder_out")
                     else f"{kinds}のファイルは会話から取り出せます（フォルダには置きません）")
    if mail:
        parts.append("メールを自動で送ります" if r.get("mail_auto") else "メールは下書きまで作ります（送るのは自分で）")
    if not files and not mail:
        parts.append("メールとファイルは出しません")
    return {"rows": rows, "result": "。".join(parts)}


def _robot_does_safe(r: dict, holes: list[dict], cur_vals: dict, now: datetime, prev: datetime | None) -> dict:
    """一覧を止めない（robots.json を手で壊されていても、カードは手順の道具名の行で出る）。"""
    try:
        return _robot_does(r, holes, cur_vals, now, prev)
    except Exception as e:
        print(f"[robot] 「このロボットがすること」を作れませんでした（続行）: {r.get('id')}: {e}")
        return {"rows": [], "result": ""}


#: 何をするロボットかの一言（説明）の長さの上限（本人が直すとき）
ROBOT_SUMMARY_MAX = 300
#: 一言を AI が書いている最中のロボットの id。画面は「AIが説明を書いています」と出す（アプリを止めると消える）
_robot_summary_running: set = set()
_robot_summary_mutex = threading.Lock()
_robot_summary_slots = threading.Semaphore(config.ROBOT_SUMMARY_MAX_PARALLEL)
#: 検証用。True なら裏のスレッドを立てずに、その場で書く
ROBOT_SUMMARY_SYNC = False


#: 値の条件の言い方（AI に渡す「値の印」の意味。「区分がこの値と同じデータを使う」）
_ROBOT_OP_WORDS = {"=": "と同じ", "==": "と同じ", "<>": "以外の", "!=": "以外の", ">": "より大きい", ">=": "以上の",
                   "<": "より小さい", "<=": "以下の", "IN": "のどれかに当たる", "NOT IN": "以外の", "LIKE": "を含む",
                   "NOT LIKE": "を含まない", "GLOB": "に合う", "NOT GLOB": "に合わない", "BETWEEN": "を端とする範囲の"}


def _robot_date_phrase(h: dict) -> str:
    """説明の文に入れる日付の言い方（今月・先月・44日前・前回の実行日）。固定のままなら登録したときの値。"""
    mode = str(h.get("mode") or "")
    if mode in ("", "fixed"):
        return str(h.get("sample") or "")
    try:
        return _robot_mode_label(mode, str(h.get("cls") or "day"), _robot_mode_n(h))
    except (KeyError, TypeError, ValueError):
        return str(h.get("label") or h.get("sample") or "")


def _robot_value_phrase(h: dict, cur_vals: dict) -> str:
    """説明の文に入れる値の言い方（44日・欠勤・勤（含む）・10）。いまの値で。"""
    v = str(cur_vals.get(h.get("key")) or h.get("value") or h.get("sample") or "")
    if h.get("kind") == "number":
        return v + _ROBOT_MOD_UNITS.get(str(h.get("unit") or ""), ("", ""))[1]
    m = h.get("match")
    return v + (f"（{ROBOT_MATCHES[m]}）" if m in _ROBOT_LIKE_MATCHES else "")


def _robot_token_meaning(h: dict) -> str:
    """値の印の意味（AI に渡す。「区分がこの値と同じデータを使う」「日付をこの数だけずらす」）。"""
    op = str(h.get("op") or "")
    if op == "LIMIT":
        return "上位この件数まで"
    if op == "MOD":
        tok = "{{" + str(h.get("key")) + "}}"
        if str(h.get("label") or "").startswith("さかのぼる"):
            return f"日付を実行した日からこの数だけさかのぼる。「{tok}前から今日まで」のように書く。{tok}には単位まで入る"
        return f"日付をこの数だけずらす。{tok}には単位まで入る"
    if op == "ARG":
        return "道具に渡す値"
    word = _ROBOT_OP_WORDS.get(op, "")
    m = h.get("match")
    if m in ("contains", "prefix", "suffix") and op in _ROBOT_EQ_OPS:
        neg = op in ("<>", "!=")
        word = {"contains": ("を含む", "を含まない"), "prefix": ("で始まる", "で始まらない"),
                "suffix": ("で終わる", "で終わらない")}[m][1 if neg else 0]
    name = str(h.get("label") or h.get("column") or "値")
    return f"{name}がこの値{word}データを使う" if word else "条件の値"


def _robot_token_lines(holes: list[dict], cur_vals: dict, now: datetime, prev: datetime | None) -> list[str]:
    """AI に渡す「値の印」の一覧（印・名前・いまの値・意味）。同じ日付（書き方が違うもの）は1つだけ。"""
    lines, groups = [], set()
    for h in holes:
        key = h.get("key")
        if not key:
            continue
        tok = "{{" + key + "}}"
        if h.get("kind") == "date":
            g = _robot_group_key(str(h.get("sample") or ""), str(h.get("cls") or "day"))
            if g in groups:
                continue
            groups.add(g)
            fixed = str(h.get("mode") or "") in ("", "fixed")
            lines.append(f"- {tok} … 日付。いまは「{_robot_date_phrase(h)}」"
                         + ("（固定）" if fixed else f"（実行した日なら {_robot_date_text_safe(h, now, prev)}）"))
        else:
            lines.append(f"- {tok} … {h.get('label') or key}。いまは「{_robot_value_phrase(h, cur_vals)}」"
                         f"（{_robot_token_meaning(h)}）")
    return lines


def _robot_summary_parts(text: str, holes: list[dict], cur_vals: dict) -> list[dict]:
    """説明の文を、文字（t）と値（k・v）の並びに。{{h2}} はいまの値に（画面は値を押せる印で出す）。知らない印は落とす。"""
    by = {h.get("key"): h for h in holes if h.get("key")}
    parts, pos = [], 0
    for m in _ROBOT_HOLE.finditer(text):
        if m.start() > pos:
            parts.append({"t": text[pos:m.start()]})
        h = by.get(m.group(1))
        end = m.end()
        if h is not None:
            parts.append({"k": h["key"], "v": _robot_date_phrase(h) if h.get("kind") == "date"
                          else _robot_value_phrase(h, cur_vals)})
            # 値には単位まで入るので、後ろに同じ単位が書いてあれば1つにまとめる（44日日 → 44日）
            unit = _ROBOT_MOD_UNITS.get(str(h.get("unit") or ""), ("", ""))[1] if h.get("kind") == "number" else ""
            if unit and text.startswith(unit, end):
                end += len(unit)
        pos = end
    if pos < len(text):
        parts.append({"t": text[pos:]})
    return parts


def _robot_token_name(h: dict) -> str:
    """直す欄に出す印の名前（〔区分〕〔今月〕）。日付は扱いの言い方。"""
    return _robot_date_phrase(h) if h.get("kind") == "date" else str(h.get("label") or h.get("key"))


def _robot_summary_clean(text: str, holes: list[dict]) -> str:
    """知らない印（{{h9}} など）を落とす。"""
    keys = {h.get("key") for h in holes}
    text = _ROBOT_HOLE.sub(lambda m: m.group(0) if m.group(1) in keys else "", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def _robot_summary_from_edit(text: str, holes: list[dict]) -> str:
    """本人が直した文の〔区分〕〔今月〕を {{h2}} {{d1}} に戻す。名前の分からない〔…〕は文字のまま残す。"""
    names: dict = {}
    for h in sorted(holes, key=lambda x: x.get("kind") == "date"):      # 名前が重なったら、値を日付より先に
        name = _robot_token_name(h)
        if name and h.get("key"):
            names.setdefault(name, h["key"])
    text = re.sub(r"〔([^〔〕]{1,60})〕",
                  lambda m: "{{" + names[m.group(1)] + "}}" if m.group(1) in names else m.group(0), text)
    return _robot_summary_clean(text, holes)


def _robot_summary_complete(text: str, holes: list[dict]) -> str:
    """AI が入れなかった値の印（区分・日数・件数など。日付は除く）を、文の終わりに「（区分: {{h2}}）」の形で足す。

    どの値でデータを絞っているかが説明から抜けないように（2026-11-22、AI が区分を入れずに書いた）。
    """
    missing = [h for h in holes if h.get("kind") != "date" and h.get("key") and "{{" + h["key"] + "}}" not in text]
    if not missing:
        return text
    add = "（" + "、".join(f"{h.get('label') or h['key']}: " + "{{" + h["key"] + "}}" for h in missing) + "）"
    return text[:-1] + add + "。" if text.endswith("。") else text + add


def _robot_summary_row(r: dict, holes: list[dict] | None = None, cur_vals: dict | None = None) -> dict:
    """一覧に載せる一言の説明。

    text は画面に出す文（値の印をいまの値に置き換えたもの）、parts は値を押せる印で出すための並び、
    edit は直す欄の文（印は〔区分〕の形）。state は running（AI が書いている）/ ok / error（書けなかった）/ none（まだ無い）。
    """
    sm = r.get("summary") if isinstance(r.get("summary"), dict) else {}
    raw = str(sm.get("text") or "")
    holes = holes if holes is not None else [h for h in (r.get("holes") or []) if isinstance(h, dict)]
    if raw and sm.get("by") == "ai":
        raw = _robot_summary_complete(raw, holes)    # AI が入れなかった値（区分など）は文の終わりに足して見せる
    parts = (_robot_summary_parts(raw, holes, cur_vals if cur_vals is not None else _robot_current_values(r))
             if raw else [])
    by = {h.get("key"): h for h in holes if h.get("key")}
    edit = _ROBOT_HOLE.sub(lambda m: f"〔{_robot_token_name(by[m.group(1)])}〕" if m.group(1) in by else "", raw)
    state = ("running" if r.get("id") in _robot_summary_running
             else "ok" if raw else "error" if sm.get("error") else "none")
    return {"text": "".join(p.get("t", p.get("v", "")) for p in parts), "parts": parts, "edit": edit,
            "by": str(sm.get("by") or ""), "at": str(sm.get("at") or ""),
            "error": str(sm.get("error") or ""), "state": state}


def _robot_summary_material(robot: dict) -> str:
    """AI に渡す材料（名前・元の質問・手順の行・会話のときの手順の説明・結果の行き先・値の印）。

    値の印（{{h2}} など）は、いまの値と意味を添えて渡し、説明の中の値はこの印で書かせる（画面でいまの値に置き換わる）。
    宛先のメールアドレスと実行する時刻は渡さない（一言に書かせない）。
    """
    holes = [h for h in (robot.get("holes") or []) if isinstance(h, dict)]
    now, prev, cur = datetime.now(), _robot_prev_run(robot), _robot_current_values(robot)
    d = _robot_does_safe(robot, holes, cur, now, prev)
    lines = [f"名前: {robot.get('name') or ''}"]
    questions = [str(q) for q in (robot.get("questions") or []) if q]
    if questions:
        lines.append("元の質問: " + " ／ ".join(questions))
    # カードでチェックを外した行（実行のときに飛ばす）は渡さない＝説明に書かせない
    steps = [s for s in (robot.get("steps") or []) if isinstance(s, dict) and not s.get("off")]
    rows = [row for row in d["rows"] if not row.get("off")]
    if rows:
        lines.append("手順（このロボットがすること）:")
        for i, row in enumerate(rows, 1):
            text = re.sub(r"（宛先 [^）]*）", "", row["text"])
            lines.append(f"{i}. {text}（できあがるもの: {'・'.join(row['outputs'])}）")
    else:
        lines.append("手順: " + " → ".join(TOOL_LABELS.get(s.get("name"), str(s.get("name"))) for s in steps))
    notes = [str((s.get("arguments") or {}).get("explanation") or "").strip()
             for s in steps if isinstance(s.get("arguments"), dict)]
    notes = [n for n in notes if n]
    if notes:
        lines.append("会話のときの AI による手順の説明（参考。中の日付・日数・区分の値は、そのときの値）:")
        lines += [f"- {n[:300]}" for n in notes[:8]]
    if d["result"]:
        lines.append(f"結果: {d['result']}")
    tokens = _robot_token_lines(holes, cur, now, prev)
    if tokens:
        lines.append("値の印（値はそのまま書かずに、この印で書く。画面ではいまの値に置き換わり、利用者が値を変えると説明も変わる）:")
        lines += tokens
    return "\n".join(lines)


def _robot_set_summary(user, rid: str, summary: dict | None) -> bool:
    """一言の説明だけを書き込む（「更新」は動かさない。開いている画面の版がずれて、保存が断られないように）。"""
    with _robots_lock:
        saved = robot_get(user, rid)
        if saved is None:                          # 書いている間に削除された。書くと消したはずのものが戻る
            return False
        if summary:
            saved["summary"] = summary
        else:
            saved.pop("summary", None)
        robot_save(user, saved, check_dup=False, touch=False)
        return True


def robot_summary_start(user, rid: str) -> str:
    """何をするロボットかの一言を、AI に書かせる（裏のスレッドで。保存も画面も待たせない）。

    戻り値: started（書き始めた）/ running（もう書いている）/ busy（混んでいる）/ off（AI が未設定）。
    書き上がったら summary {text, by: "ai", at} に入れる。書けなければ error を残す（前の文があれば残したまま）。
    書いている間に本人が直していたら、上書きしない。
    """
    if not llm.is_configured():
        return "off"
    with _robot_summary_mutex:
        if rid in _robot_summary_running:
            return "running"
        if not _robot_summary_slots.acquire(blocking=False):
            return "busy"
        _robot_summary_running.add(rid)
    try:
        model = models.current(user)               # スレッドの外で決める（パーソナライズの書き直しと同じ）
    except Exception:
        model = None                               # モデルの一覧が取れないときは既定のモデル
    started = chats.now()

    def _run():
        rag.set_current_user(user)                 # トークンの記録に、誰の分かを残す
        try:
            for attempt in range(3):
                robot = robot_get(user, rid)
                if robot is None:
                    return
                try:
                    text = llm.describe_robot(_robot_summary_material(robot), model=model)
                    # 材料に無い印（{{h9}} など）は落とす
                    text = _robot_summary_clean(text, [h for h in (robot.get("holes") or []) if isinstance(h, dict)])
                    if not text:
                        raise ValueError("AIの説明が空で返ってきました。")
                    error = ""
                except Exception as e:
                    text, error = "", str(e)[:200]
                    print(f"[robot] 説明を書けませんでした（{getattr(user, 'username', user)}・{rid}）: {e}")
                with _robots_lock:
                    latest = robot_get(user, rid)
                    if latest is None:
                        return
                    cur = latest.get("summary") if isinstance(latest.get("summary"), dict) else {}
                    if cur.get("by") == "user" and str(cur.get("at") or "") >= started:
                        return                     # 書いている間に本人が直した。そちらを残す
                    if not error and attempt < 2 and _robot_off_pattern(latest) != _robot_off_pattern(robot):
                        continue                   # 書いている間に、飛ばす行が変わった。いまの行で書き直す（古い行の説明は入れない）
                    if error:
                        new = ({**cur, "error": error} if cur.get("text")
                               else {"text": "", "by": "ai", "at": chats.now(), "error": error})
                    else:
                        new = {"text": text, "by": "ai", "at": chats.now()}
                    _robot_set_summary(user, rid, new)
                return
        except Exception as e:
            print(f"[robot] 説明を書き込めませんでした（{rid}）: {e}")
        finally:
            with _robot_summary_mutex:
                _robot_summary_running.discard(rid)
            _robot_summary_slots.release()

    if ROBOT_SUMMARY_SYNC:
        _run()
    else:
        threading.Thread(target=_run, daemon=True, name="aiagent-robot-summary").start()
    return "started"


def _robot_steps_detail(steps: list[dict], holes: list[dict] | None = None) -> list[dict]:
    """詳細表示用: 手順ごとの中身（SQLはそのまま、他の道具は引数）。{{d1}} は〔先月〕のように見せる。"""
    out = []
    for i, s in enumerate(steps, 1):
        args = s.get("arguments") or {}
        if s.get("name") in tools.SQL_TOOLS and isinstance(args.get("sql"), str):
            text = args["sql"]
        else:
            text = json.dumps({k: v for k, v in args.items() if k != "explanation"},
                              ensure_ascii=False, indent=1)
        text = _robot_show_tokens(text, holes or [])
        out.append({"i": i, "name": s.get("name"), "label": TOOL_LABELS.get(s.get("name"), s.get("name")),
                    "text": text[:4000], "explanation": str(args.get("explanation") or ""),
                    "off": bool(s.get("off"))})     # カードでチェックを外した行の手順（実行のときに飛ばす）
    return out


def _robot_row(r: dict, settings: dict | None = None, mail=None) -> dict:
    """画面の一覧に出す形（本人の一覧・管理者の一覧）。詳細（手順の中身）は steps_detail に。

    mail … メールの決めごと（mailer.settings()）。一覧で何度も読まないよう、呼ぶ側で1回読んで渡す。
    """
    steps = r.get("steps") or []
    notify_to = [str(a) for a in (r.get("notify_to") or [])]
    # 失敗したときの知らせ先が、登録したあとで「メール設定」の許可から外れることがある。
    # そのままだと、失敗した瞬間に知らせも届かず、誰も気づかない。一覧の時点で印を出す
    notify_invalid = []
    if notify_to:
        try:
            if mail is None:
                import mailer
                mail = mailer.settings()
            notify_invalid = [a for a in notify_to if not mail.allows(a)]
        except Exception as e:
            print(f"[robot] 知らせ先の確認をできませんでした（続行）: {e}")
    nxt = _robot_try_wait(r)
    sch = _robot_schedule_norm(r)
    holes = [h for h in (r.get("holes") or []) if isinstance(h, dict)]
    now = datetime.now()
    prev = _robot_prev_run(r)
    cur_vals = _robot_current_values(r)
    floor_min = float((settings or robot_settings()).get("min_interval_hours") or 0) * 60
    floor_blocked = bool(floor_min > 0 and 0 < sch["interval_minutes"] < floor_min)
    try:
        nxt_s = None if floor_blocked else robot_next_scheduled(r)
    except (TypeError, ValueError):
        nxt_s = None
    return {"id": r.get("id"), "name": r.get("name") or "（無題）",
            # 画面が持つ版。保存のときに送り返してもらい、管理者が止めたあとの
            # 古い画面からの保存を見分ける（robots_update）
            "updated_at": str(r.get("updated_at") or ""),
            "n_steps": len(steps),
            # 実行のときに動く手順の数（カードでチェックを外した行の手順を除く）
            "n_run": sum(1 for s in steps if not (isinstance(s, dict) and s.get("off"))),
            "schedule": {**sch, "next_at": nxt_s.isoformat(timespec="minutes") if nxt_s else "",
                         # 管理者の最低間隔より短い設定。動かない（間隔を直すまで）
                         "floor_blocked": floor_blocked},
            "mail_auto": bool(r.get("mail_auto")),
            "notify_to": notify_to,
            "notify_invalid": notify_invalid,     # 許可から外れていて、知らせが届かない宛先
            "history": [h for h in (r.get("history") or []) if isinstance(h, dict)][-ROBOT_HISTORY_MAX:],
            "has_mail_steps": any(s.get("name") == "compose_email" for s in steps),
            "mail_table": bool(r.get("mail_table")),     # 昔のロボット（この欄が無い）は付けない
            "mail_steps": _robot_mail_steps(steps, holes),
            "steps_detail": _robot_steps_detail(steps, holes),
            # 実行日で変わる値（扱いと、今日ならこの値）
            "dates": [{"key": h["key"], "label": h.get("label"), "mode": h.get("mode"), "sample": h.get("sample"),
                       "now": _robot_date_text_safe(h, now, prev), "n": h.get("n"), "cls": h.get("cls") or "day",
                       # カードで扱いを変えるための読み方と、選べる扱い
                       "title": _robot_date_title(str(h.get("sample") or ""), str(h.get("cls") or "day")),
                       "modes": _robot_card_modes(str(h.get("cls") or "day")),
                       # 同じ日付（書き方が違っても）をカードで1行にまとめる鍵（登録画面と同じ）
                       "group": _robot_group_key(str(h.get("sample") or ""), str(h.get("cls") or "day"))}
                      for h in holes if h.get("kind") == "date"],
            "owner": str((r.get("owner") or {}).get("username") or ""),
            # 間隔の決めごとで、まだ実行できないならその時刻（画面はボタンを止めて理由を出す）
            "next_run": nxt.isoformat(timespec="seconds") if nxt else "",
            "has_file_steps": any(s.get("name") in tools.FOLDER_TOOLS for s in steps),
            "folder_out": bool(r.get("folder_out")),
            "folder_stamp": r.get("folder_stamp") is not False,
            "folder_overwrite": bool(r.get("folder_overwrite")),
            "tools": [TOOL_LABELS.get(s.get("name"), s.get("name")) for s in steps],
            # このロボットがすること（手順を日本語の行に。行ごとの変えられる値の鍵と、結果の行き先の一言）
            "does": _robot_does_safe(r, holes, cur_vals, now, prev),
            # 何をするロボットかの一言（AI が手順から書く・本人が直せる）と、いま書いているか
            "summary": _robot_summary_row(r, holes, cur_vals),
            "questions": list(r.get("questions") or []),
            # あとで変えられる値（昔の「穴」も）。value がいまの値（カードで決めた値。無ければ登録時の値）
            "holes": [{"key": h.get("key"), "label": h.get("label"), "kind": h.get("kind"), "sample": h.get("sample"),
                       "value": cur_vals.get(h.get("key"), h.get("sample")), "unit": h.get("unit") or "",
                       "int": bool(h.get("int")), "min": h.get("min"), "edit": bool(h.get("edit")),
                       "choices": _robot_value_choices(h),
                       # 一致のしかた（「=」の条件の文字だけ変えられる）と、データから候補を探せるか（種類の多い列）
                       "op": h.get("op") or "", "match": h.get("match") or "exact",
                       "match_label": ROBOT_MATCHES[h["match"]] if h.get("match") in _ROBOT_LIKE_MATCHES else "",
                       "can_match": h.get("kind") == "text" and h.get("op") in _ROBOT_EQ_OPS,
                       "search": bool(h.get("kind") == "text" and h.get("table") and h.get("column")
                                      and h.get("op") not in _ROBOT_LIKE_OPS),
                       # いま当たる値を出せるか（文字で、表と列と条件の形が分かるもの）と、LIKE の言葉の探し方
                       "preview": bool(h.get("kind") == "text" and h.get("table") and h.get("column")
                                       and h.get("op") in _ROBOT_PREVIEW_OPS),
                       "like": (_robot_shape_match(_robot_like_shape(r, str(h.get("key") or "")))
                                if h.get("op") in _ROBOT_LIKE_OPS else "")}
                      for h in holes if h.get("kind") != "date"],
            "tables": list(r.get("tables") or []),
            "from_title": r.get("from_title") or "",
            "created_at": r.get("created_at") or "", "updated_at": r.get("updated_at") or "",
            "last_run": r.get("last_run") or "", "last_status": r.get("last_status") or "",
            "last_message": r.get("last_message") or ""}


def _robot_rows(user) -> list[dict]:
    """一覧を画面の形で。決めごとの読み込みは1回で済ませる。"""
    settings = robot_settings()
    import mailer
    try:
        mail = mailer.settings()
    except Exception:
        mail = None

    def there(cid) -> bool:
        return bool(cid) and chats._chat_file(user, str(cid)).exists()

    out = []
    for r in robots_list(user):
        row = _robot_row(r, settings, mail)
        # カードから会話を開けるように（元の会話・実行履歴の各回の結果）。本人の一覧にだけ付ける。
        # もう消えている会話は、画面が「開く」を出さない（押してから「ありません」にしない）
        row["from_chat"] = str(r.get("from_chat") or "")
        row["from_alive"] = there(row["from_chat"])
        row["history"] = [{**h, "alive": there(h.get("chat_id"))} for h in row["history"]]
        out.append(row)
    return out


def _robot_question_times(chat: dict, steps: list[dict]) -> dict:
    """手順の番号 → その手順の質問をした時刻（画面の記録の at）。質問の数が合わなければ空（会話の作成日時で見る）。"""
    times = [parse_dt(i.get("at")) for i in (chat.get("render_log") or [])
             if isinstance(i, dict) and i.get("role") == "user" and i.get("kind") == "text"]
    n_user = sum(1 for m in (chat.get("messages") or []) if isinstance(m, dict) and m.get("role") == "user")
    if len(times) != n_user:
        return {}
    return {i: times[s["turn"]] for i, s in enumerate(steps)
            if 0 <= s["turn"] < len(times) and times[s["turn"]] is not None}


def _robot_turns(steps: list[dict]) -> list[dict]:
    turns: list[dict] = []
    for i, s in enumerate(steps):
        if not turns or turns[-1]["turn"] != s["turn"]:
            turns.append({"turn": s["turn"], "question": s["question"], "steps": []})
        args = s.get("arguments") or {}
        summary = (str(args.get("sql", ""))[:300] if s["name"] in tools.SQL_TOOLS
                   else json.dumps({k: v for k, v in args.items()
                                    if k not in ("explanation",)},
                                   ensure_ascii=False)[:300])
        turns[-1]["steps"].append({"i": i, "name": s["name"],
                                   "label": TOOL_LABELS.get(s["name"], s["name"]),
                                   "summary": summary})
    return turns


@bp_chat.get("/api/robots")
@login_required
def robots_index():
    return jsonify({"robots": _robot_rows(g.user)})


@bp_chat.post("/api/robots/extract")
@login_required
def robots_extract():
    """会話から手順の候補を取り出す（登録ダイアログに出す。まだ保存しない）。"""
    body = _body()
    chat = chats.load_chat(g.user, str(body.get("chat_id") or ""))
    if chat is None:
        return jsonify({"error": "この会話は見つかりませんでした。"}), 404
    try:
        upto = int(body.get("upto")) if body.get("upto") not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify({"error": "発言の番号が正しくありません。"}), 400
    steps = [s for s in _robot_steps_from_chat(chat) if upto is None or s["turn"] <= upto]
    base = parse_dt(chat.get("created_at")) or datetime.now()
    # 「先月」などの初期値は、その手順の質問をした時刻から見る（古い会話に今日足した質問もあるので、
    # 会話を始めた日では外れる）。メールの件名・本文を直したあとの取り直しも、その質問の時刻で
    bases = _robot_question_times(chat, steps)
    mail_steps = _robot_mail_steps(steps)
    for ms in mail_steps:
        ms["base"] = (bases.get(ms["i"]) or base).isoformat(timespec="seconds")
    return jsonify({"ok": True, "title": chat.get("title") or "",
                    "turns": _robot_turns(steps), "candidates": _robot_candidates(steps),
                    "base": base.isoformat(timespec="seconds"),
                    "dates": _robot_date_groups(steps, base, bases),
                    "values": _robot_value_groups(steps),       # あとで変えられる値の候補
                    "mail_steps": mail_steps,
                    "result_numbers": _robot_result_numbers(chat),
                    "has_mail_steps": any(s["name"] == "compose_email" for s in steps),
                    **_robot_folder_defaults(steps)})


@bp_chat.post("/api/robots/detect")
@login_required
def robots_detect():
    """文字列の中の日付らしい値を返す（登録画面で件名・本文を直したあとの候補の取り直し）。AIは呼ばない。"""
    body = _body()
    try:
        step = max(0, int(body.get("step") or 0))       # どのメールの手順か（場所の「手順N」に使う）
    except (TypeError, ValueError):
        step = 0
    if "subject" in body or "mail_body" in body:        # 件名と本文を分けて渡すと、場所が「件名」「本文」になる
        args = {"subject": str(body.get("subject") or "")[:2000], "body": str(body.get("mail_body") or "")[:20000]}
    else:
        args = {"body": str(body.get("text") or "")[:20000]}
    steps = [{"name": "compose_email", "arguments": args, "produced": [], "question": ""}]
    groups = _robot_date_groups(steps, parse_dt(body.get("base")) or datetime.now())
    for gr in groups:
        gr["places"] = []
        for w in gr["where"]:
            w["step"] = step
            w["place"] = w["place"].replace("手順1 ", f"手順{step + 1} ", 1)
    return jsonify({"ok": True, "dates": groups})


@bp_chat.post("/api/robots/save")
@login_required
def robots_save():
    body = _body()
    name = str(body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "マイロボットの名前を入力してください。"}), 400
    if len(name) > ROBOT_NAME_MAX:
        return jsonify({"error": f"名前は {ROBOT_NAME_MAX} 文字以内にしてください。"}), 400
    chat = chats.load_chat(g.user, str(body.get("chat_id") or ""))
    if chat is None:
        return jsonify({"error": "この会話は見つかりませんでした。"}), 404
    try:
        upto = int(body.get("upto")) if body.get("upto") not in (None, "") else None
        include = ({int(t) for t in body.get("turns")}
                   if isinstance(body.get("turns"), list) else None)
    except (TypeError, ValueError):
        return jsonify({"error": "発言の番号が正しくありません。"}), 400
    steps = [s for s in _robot_steps_from_chat(chat) if upto is None or s["turn"] <= upto]
    # メールの件名・本文は登録時に直せる（本文は登録時の文章のまま送られるので、ここで定型にしておく）
    edits = body.get("mail_edits") if isinstance(body.get("mail_edits"), dict) else {}
    for k, ed in edits.items():
        try:
            idx = int(k)
        except (TypeError, ValueError):
            continue
        if not (0 <= idx < len(steps)) or steps[idx]["name"] != "compose_email" or not isinstance(ed, dict):
            continue
        for f, cap in (("subject", 200), ("body", 20000)):
            if f in ed:
                steps[idx]["arguments"][f] = str(ed[f] or "")[:cap]
    try:
        # 昔の「穴」（聞く型）は画面からは来ないが、口としては残す（保存済みの形と同じ）
        holes = _robot_apply_holes(steps, [h for h in (body.get("holes") or [])
                                           if isinstance(h, dict)])
        holes += _robot_apply_dates(steps, [d for d in (body.get("dates") or []) if isinstance(d, dict)])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    kept = [s for s in steps if include is None or s["turn"] in include]
    if not kept:
        return jsonify({"error": "手順が1つもありません。道具（SQLの実行やグラフなど）を"
                                 "使ったやり取りを含めてください。"}), 400
    # 外した質問の結果（result_id）を使う手順が残っていると、実行時に必ず失敗する
    produced_all = {rid for s in steps for rid in _as_ids(s.get("produced"))}
    produced_kept = {rid for s in kept for rid in _as_ids(s.get("produced"))}
    for n, s in enumerate(kept, 1):
        blob = json.dumps(s["arguments"], ensure_ascii=False)
        lost = [p for p in (produced_all - produced_kept) if p in blob]
        if lost:
            return jsonify({"error": f"手順{n}（{TOOL_LABELS.get(s['name'], s['name'])}）は、"
                                     "外した質問で取ったデータを使っています。"
                                     "その質問も含めてください。"}), 400
    limit_steps = robot_settings()["max_steps"]
    if len(kept) > limit_steps:
        return jsonify({"error": f"手順が {len(kept)} 個あります。1つのマイロボットに入れられる手順は"
                                 f" {limit_steps} 個までです（管理者が決めています）。含める質問を減らしてください。"}), 400
    used = json.dumps([s["arguments"] for s in kept], ensure_ascii=False)
    holes = [h for h in holes if "{{" + h["key"] + "}}" in used]
    scope = build_scope({f.name: [] for f in db.list_db_files()})
    # 使う表。Excel出力の sheets[].sql のような入れ子の SQL も見る
    # ユーザー定義ツールの手順は、引数にSQLを持たない（SQLはツールの定義の側にある）。
    # 見ないと「使う表」から漏れ、その表の削除・改名がロボットに届かない
    custom_sql = {t.get("name"): str(t.get("sql") or "")
                  for t in custom_tools.collect_everywhere(include_disabled=True)}
    tool_tables = {t["table"] for s in kept if custom_sql.get(s.get("name"))
                   for t in tables_in_sql(custom_sql[s["name"]], scope, limit=200)}
    tables = sorted(tool_tables | {t["table"] for s in kept for sql in _robot_sqls(s["arguments"])
                     for t in tables_in_sql(sql, scope, limit=200)})
    questions = []
    for s in kept:
        if s["question"] and s["question"] not in questions:
            questions.append(s["question"])
    # フォルダ出力の決めごと。画面で指定があればそれ、無ければ元の会話の指定から
    fd = _robot_folder_defaults(kept)
    robot = {"id": None, "name": name, "from_chat": chat.get("id"),
             "from_title": chat.get("title") or "", "questions": questions,
             "steps": [{"name": s["name"], "arguments": s["arguments"],
                        "produced": s.get("produced")} for s in kept],
             "holes": holes, "tables": tables,
             "folder_out": bool(body.get("folder_out", fd["folder_out"])),
             "folder_stamp": bool(body.get("folder_stamp", fd["folder_stamp"])),
             "folder_overwrite": bool(body.get("folder_overwrite", fd["folder_overwrite"])),
             # 定期実行で名乗る本人（権限は登録時のもの）
             "owner": _owner_snapshot(g.user),
             # 実行のたびに、作ったメールの下書きをそのまま送る（下書きを作る手順があるときだけ）
             "mail_auto": bool(body.get("mail_auto", True)) and any(s["name"] == "compose_email" for s in kept),
             # 結果の表を本文の末尾に付ける（本文の数字は登録時のままなので、新しい数字は表で届ける）
             "mail_table": bool(body.get("mail_table", True)),
             "notify_to": []}
    if "notify_to" in body:
        try:
            robot["notify_to"] = _robot_notify_check(body.get("notify_to"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    if isinstance(body.get("schedule"), dict):
        try:
            robot["schedule"] = _robot_schedule_from_body(body, robot, robot_settings())
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
    try:
        saved = robot_save(g.user, robot)
    except RobotConflict as e:
        return jsonify({"error": str(e), "duplicate": True}), 409
    except ValueError as e:
        return jsonify({"error": str(e)}), (409 if str(e) == _ROBOTS_BROKEN else 400)
    print(f"[robot] 登録: 「{name}」{len(kept)}手順・変わる値{len(holes)}（{g.user.username}）")
    robot_summary_start(g.user, saved["id"])     # 何をするロボットかの一言を、AI に裏で書かせる（保存は待たせない）
    # 返す行は読み直したものから（書き上がっていれば一言、書いている最中なら「書いています」が載る）
    return jsonify({"ok": True, "robot": _robot_row(robot_get(g.user, saved["id"]) or saved),
                    "robots": _robot_rows(g.user)})


@bp_chat.post("/api/robots/run")
@login_required
def robots_run():
    body = _body()
    robot = robot_get(g.user, str(body.get("id") or ""))
    if robot is None:
        return jsonify({"error": "マイロボットが見つかりません。"}), 404
    # あとで変えられる値（昔の穴も）は、いまの値で動く。値が来ていれば（昔の「穴」の口）その回だけそれで
    values = body.get("values") if isinstance(body.get("values"), dict) else {}
    values = {**_robot_current_values(robot), **{str(k): v for k, v in values.items() if str(v or "").strip()}}
    missing = _robot_missing_tables(robot)
    if missing:
        return jsonify({"error": f"表 {'、'.join(missing)} が見つかりません"
                                 "（改名・削除された可能性）。マイロボットを作り直すか、"
                                 "その表を使う行のチェックを外してください（外した行は飛ばして動かせます）。"}), 400
    # 「いま試す」は管理者の最低間隔の対象外。連打だけ止める（次回の予定は動かさない）
    nxt = _robot_try_wait(robot)
    if nxt is not None:
        return jsonify({"error": f"続けて押しています。次に試せるのは {nxt:%H:%M} 以降です"
                                 f"（{ROBOT_TRY_GAP_MINUTES} 分あけてください）。",
                        "next_run": nxt.isoformat(timespec="seconds")}), 409
    # 定期実行は「登録した時点の権限」で動く。手で実行したこの機会に写しを取り直しておく
    # （管理者でなくなった人のロボットが、いつまでも管理者の道具を使わないように）
    if robot.get("owner") != _owner_snapshot(g.user):
        robot["owner"] = _owner_snapshot(g.user)
        try:
            robot_save(g.user, robot, check_dup=False)
        except ValueError:
            pass
    chat, ok, message = _robot_execute(g.user, robot, values)
    if chat is None:
        return jsonify({"error": message}), 409
    print(f"[robot] {'OK' if ok else 'NG'} 「{robot.get('name')}」（{g.user.username}）: {message[:80]}")
    return jsonify({"ok": True, "run_ok": ok, "message": message,
                    "chat_id": chat.get("id"), "title": chat.get("title", ""),
                    "items": _web_log(chat["render_log"]),
                    "robots": _robot_rows(g.user)})


@bp_chat.post("/api/robots/update")
@login_required
def robots_update():
    body = _body()
    robot = robot_get(g.user, str(body.get("id") or ""))
    if robot is None:
        return jsonify({"error": "マイロボットが見つかりません。"}), 404
    # 画面を開いたあとに、管理者がこのロボットを止めていたら（版が変わっていたら）断る。
    # 断らないと、開きっぱなしの古い画面で定期実行の設定を保存しただけで、
    # 止められたはずの定期実行が黙って再開してしまう。
    # 版を送ってこない古い画面は、これまでどおり通す
    stamp = body.get("stamp")
    if stamp is not None and str(stamp) != str(robot.get("updated_at") or ""):
        return jsonify({"error": "この画面を開いたあとに、このマイロボットが変更されました"
                                 "（管理者が定期実行や自動送信を止めた可能性があります）。"
                                 "一覧を読み直したので、内容を確かめてからもう一度操作してください。",
                        "stale": True}), 409
    changed = False
    rows_changed = False                # 飛ばす行が変わったか（変わったら、AI が書いた一言を書き直させる）
    if "name" in body:
        name = str(body.get("name") or "").strip()
        if not name or len(name) > ROBOT_NAME_MAX:
            return jsonify({"error": f"名前は 1〜{ROBOT_NAME_MAX} 文字で入力してください。"}), 400
        robot["name"] = name
        changed = True
    # フォルダ出力の決めごと（作り直さずに変えられる）
    for key in ("folder_out", "folder_stamp", "folder_overwrite"):
        if key in body:
            robot[key] = bool(body[key])
            changed = True
    if "mail_auto" in body:
        robot["mail_auto"] = bool(body["mail_auto"]) and any(
            s.get("name") == "compose_email" for s in robot.get("steps") or [])
        changed = True
    if "mail_table" in body:
        robot["mail_table"] = bool(body["mail_table"])
        changed = True
    if "rows_off" in body:
        # 「このロボットがすること」でチェックを外した行（実行のときに飛ばす。手順は残すので、戻せばまた動く）
        was = _robot_off_pattern(robot)
        try:
            _robot_set_rows_off(robot, body.get("rows_off"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        rows_changed = _robot_off_pattern(robot) != was
        changed = True
    if "schedule" in body:
        try:
            robot["schedule"] = _robot_schedule_from_body(body, robot, robot_settings())
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        changed = True
    if "notify_to" in body:
        try:
            robot["notify_to"] = _robot_notify_check(body.get("notify_to"))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        changed = True
    if "summary" in body:
        # 何をするロボットかの一言を本人が直す（空なら消す）。直したものは「自分で書いた説明」になる
        text = re.sub(r"\s+", " ", str(body.get("summary") or "")).strip()
        if len(text) > ROBOT_SUMMARY_MAX:
            return jsonify({"error": f"説明は {ROBOT_SUMMARY_MAX} 文字以内にしてください。"}), 400
        # 〔区分〕〔今月〕のように書いた所は値の印に戻す（画面ではいまの値が入る）
        text = _robot_summary_from_edit(text, [h for h in (robot.get("holes") or []) if isinstance(h, dict)])
        if text:
            robot["summary"] = {"text": text, "by": "user", "at": chats.now()}
        else:
            robot.pop("summary", None)
        changed = True
    holes = [h for h in (robot.get("holes") or []) if isinstance(h, dict)]
    touched: set = set()          # 値か一致のしかたを変えた文字の値（0件の確認の対象）
    if "values" in body:
        # あとで変えられる値（昔の穴も）。ここで決めた値が、次の実行（いま試す・定期実行）から効く
        vals = body.get("values")
        if not isinstance(vals, dict) or not vals:
            return jsonify({"error": "変える値の形が正しくありません。"}), 400
        by = {h.get("key"): h for h in holes if h.get("kind") != "date"}
        sch_vals = robot["schedule"].get("values") if isinstance(robot.get("schedule"), dict) else None
        for k, v in vals.items():
            h = by.get(str(k))
            if h is None:
                return jsonify({"error": "変える値が見つかりません。画面を開き直してください。"}), 400
            try:
                h["value"] = _robot_check_value(h, v)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            if isinstance(sch_vals, dict):
                sch_vals.pop(h["key"], None)     # 昔の「定期実行のたびに使う値」より、ここで決めた値を使う
            touched.add(h["key"])
        changed = True
    if "matches" in body:
        # 一致のしかた（完全に一致／含む／パターン）。「=」（<>・!=）の条件の文字の値だけ
        ms = body.get("matches")
        if not isinstance(ms, dict) or not ms:
            return jsonify({"error": "一致のしかたの形が正しくありません。"}), 400
        by = {h.get("key"): h for h in holes if h.get("kind") == "text"}
        for k, m in ms.items():
            h = by.get(str(k))
            if h is None or h.get("op") not in _ROBOT_EQ_OPS:
                return jsonify({"error": "この値は一致のしかたを変えられません。"}), 400
            if m not in ROBOT_MATCHES:
                return jsonify({"error": "一致のしかたは「完全に一致」「含む」「で始まる」「で終わる」から選んでください。"}), 400
            if m == "exact":
                h.pop("match", None)
            else:
                h["match"] = m
            touched.add(h["key"])
        changed = True
    if touched and not body.get("confirm"):
        # いまのデータに1件も当たらない値なら、保存する前に確かめる（打ち間違いで次の実行が0件になるのを防ぐ）
        cur = _robot_current_values(robot)
        for h in holes:
            if (h.get("key") in touched
                    and _robot_value_hits(h, cur.get(h["key"], ""), _robot_like_shape(robot, h["key"])) == 0):
                how = {"contains": "を含む値", "prefix": "で始まる値", "suffix": "で終わる値"}.get(h.get("match") or "", "")
                return jsonify({"error": f"「{h.get('label')}」の「{cur.get(h['key'], '')}」{how}は、いまのデータには1件もありません"
                                         "（このまま保存すると、次の実行で0件になります）。このまま保存しますか？",
                                "confirm": True, "key": h["key"]}), 409
    if "dates" in body:
        # 実行日で変わる値の扱い（先月・44日前・固定のまま…）。数を持つ扱いは "days_ago:44" の形
        ds = body.get("dates")
        if not isinstance(ds, dict) or not ds:
            return jsonify({"error": "変える扱いの形が正しくありません。"}), 400
        by = {h.get("key"): h for h in holes if h.get("kind") == "date"}
        for k, ms in ds.items():
            h = by.get(str(k))
            if h is None:
                return jsonify({"error": "変える値が見つかりません。画面を開き直してください。"}), 400
            mode, _, n_text = str(ms or "").partition(":")
            cls = str(h.get("cls") or "day")
            try:
                if mode == "fixed":
                    h.update({"mode": "fixed", "label": "固定のまま"})
                    h.pop("n", None)
                    continue
                if mode not in ROBOT_DATE_MODES:
                    raise ValueError(f"日付の扱い「{mode}」は選べません。")
                if cls not in ROBOT_DATE_MODES[mode][1]:
                    raise ValueError(f"「{h.get('sample')}」に「{_robot_mode_label(mode, cls, n_text or '◯')}」の扱いは付けられません。")
                n = _robot_mode_n({"mode": mode, "n": n_text, "cls": cls}) if mode in ROBOT_DATE_N_MAX else None
                if n is None and n_text:
                    raise ValueError(f"日付の扱い「{mode}」に数は付けられません。")
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            h["mode"], h["label"] = mode, _robot_mode_label(mode, cls, n)
            if n is None:
                h.pop("n", None)
            else:
                h["n"] = n
        changed = True
    if changed:
        robot["owner"] = _owner_snapshot(g.user)   # いまの権限の写しにする（定期実行で名乗るため）
    if not changed:
        return jsonify({"error": "変える内容がありません。"}), 400
    if "summary" not in body:
        # 画面を開いている間に AI が書き上げた一言を、ここで最初に読んだ古い写しで消さない
        latest = robot_get(g.user, robot["id"])
        if latest is not None:
            if isinstance(latest.get("summary"), dict):
                robot["summary"] = latest["summary"]
            else:
                robot.pop("summary", None)
    try:
        robot_save(g.user, robot, check_dup=("name" if "name" in body else False))
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if rows_changed:
        # 飛ばす行が変わると「何をするロボットか」も変わる。AI が書いた一言は、動かす行だけで書き直させる（裏で）。
        # 本人が書いた説明はそのまま（直すかどうかは本人が決める）
        sm = robot.get("summary") if isinstance(robot.get("summary"), dict) else {}
        if sm.get("text") and sm.get("by") == "ai":
            robot_summary_start(g.user, robot["id"])
    return jsonify({"ok": True, "robots": _robot_rows(g.user)})


@bp_chat.post("/api/robots/choices")
@login_required
def robots_choices():
    """あとで変えられる文字の値の候補を、データから探す（カードの入力欄。打った文字を含む値を多い順に20件）。"""
    body = _body()
    robot = robot_get(g.user, str(body.get("id") or ""))
    if robot is None:
        return jsonify({"error": "マイロボットが見つかりません。"}), 404
    h = next((x for x in (robot.get("holes") or []) if isinstance(x, dict)
              and x.get("key") == str(body.get("key") or "") and x.get("kind") == "text"), None)
    if h is None:
        return jsonify({"error": "その値は見つかりません。"}), 404
    return jsonify({"ok": True, "choices": _robot_search_choices(h, str(body.get("q") or "").strip()[:100])})


@bp_chat.post("/api/robots/hits")
@login_required
def robots_hits():
    """いま当たる値（カードの入力欄の下）。保存する前の値と一致のしかたで、いまのデータの何に当たるかを返す。"""
    body = _body()
    robot = robot_get(g.user, str(body.get("id") or ""))
    if robot is None:
        return jsonify({"error": "マイロボットが見つかりません。"}), 404
    h = next((x for x in (robot.get("holes") or []) if isinstance(x, dict)
              and x.get("key") == str(body.get("key") or "") and x.get("kind") == "text"), None)
    if h is None:
        return jsonify({"error": "その値は見つかりません。"}), 404
    match = body.get("match")
    if match is not None and match not in ROBOT_MATCHES:
        return jsonify({"error": "一致のしかたは「完全に一致」「含む」「で始まる」「で終わる」から選んでください。"}), 400
    try:
        value = _robot_check_value(h, body.get("value"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "hits": _robot_value_preview(h, value, match, _robot_like_shape(robot, h["key"]))})


@bp_chat.post("/api/robots/describe")
@login_required
def robots_describe():
    """何をするロボットかの一言を AI に書かせる（カードの「AIで説明を作る」「AIで書き直す」）。裏で書くので待たせない。"""
    rid = str(_body().get("id") or "")
    if robot_get(g.user, rid) is None:
        return jsonify({"error": "マイロボットが見つかりません。"}), 404
    state = robot_summary_start(g.user, rid)
    if state == "off":
        return jsonify({"error": "AIが未設定のため、説明を作れません（管理者が「モデル設定」で接続先を設定すると使えます）。"
                                 "「自分で書く」で書くことはできます。"}), 400
    if state == "busy":
        return jsonify({"error": "いま説明を書いているロボットが多いので、少し待ってからもう一度押してください。"}), 409
    return jsonify({"ok": True, "state": state, "robots": _robot_rows(g.user)})


@bp_chat.post("/api/robots/delete")
@login_required
def robots_delete():
    try:
        deleted = robot_delete(g.user, str(_body().get("id") or ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    return jsonify({"ok": True, "deleted": bool(deleted),
                    "robots": _robot_rows(g.user)})


# --- この答えはどうだったか（利用者が押したものを受け取る） ------------------------
# 押されるのは1つの質問につき多くて1回。書くのは追記1行だけなので、
# 会話の保存とは別系統にしてある（会話を消しても要望は残す）。

#: 画面から受け取ってよい種類。種類の一覧は usage 側に1つだけ置いてある
#: （2か所に書くと、片方に足したときにもう片方で弾かれる）。
#: gap はAIの申告と自動の記録だけが書くので、画面からは受け取らない。
#: 代わりに、その申告に対する本人の返事を2つ受け取る。
_FB_FROM_UI = (set(usage.FEEDBACK_KINDS) - {"gap"}) | {"gap_confirm", "gap_dismiss"}


def _fb_turn_facts(chat: dict, turn: int) -> dict:
    """その質問の「質問文・何で答えたか・使った表」を会話ファイルから取り直す。

    画面から送られた値は信じない。信じると、あとで集計の根拠にできない
    （押した人が書き換えられる値の上に、要望の一覧を作ることになる）。
    """
    log = (chat or {}).get("render_log") or []
    # その質問から、次の質問の手前まで
    start, end = None, len(log)
    seen = -1
    for i, x in enumerate(log):
        if x.get("role") == "user" and x.get("kind") == "text":
            seen += 1
            if seen == turn:
                start = i
            elif start is not None:
                end = i
                break
    if start is None:
        return {"question": "", "basis": "", "tables": []}
    span = log[start:end]
    tables, used_sql, used_doc = [], False, False
    for x in span:
        if x.get("kind") == "sql":
            used_sql = True
            for t in (x.get("tables") or []):
                name = t.get("table") if isinstance(t, dict) else str(t)
                if name and name not in tables:
                    tables.append(str(name))
        elif x.get("kind") == "sources":
            used_doc = True
    return {"question": str(span[0].get("content") or "")[:300],
            "basis": ("both" if used_sql and used_doc else
                      "doc" if used_doc else "sql" if used_sql else ""),
            "tables": tables[:20]}


@bp_chat.post("/api/feedback")
@login_required
def feedback_post():
    body = _body()
    kind = str(body.get("kind") or "").strip()
    if kind not in _FB_FROM_UI:
        return jsonify({"error": "その評価は受け取れません。"}), 400
    try:
        turn = int(body.get("turn"))
    except (TypeError, ValueError):
        return jsonify({"error": "どの質問についてかが分かりません。"}), 400
    if turn < 0:
        return jsonify({"error": "どの質問についてかが分かりません。"}), 400
    chat_id = str(body.get("chat_id") or "").strip()[:64]
    chat = chats.load_chat(g.user, chat_id) if chat_id else None
    if chat_id and chat is None:
        # 自分の会話しか読めない作りなので、読めない＝自分のものではない。
        # そのまま記録すると、他人の会話の行に印が付いてしまう
        return jsonify({"error": "その会話は見つかりません。"}), 404
    facts = _fb_turn_facts(chat or {}, turn)
    # 「この取り方で合っている／違う」（sql_ok / sql_ng）は、検算の材料として
    # SQL文そのものが入ってくる。300字だとほぼ必ず途中で切れて、後から読んでも
    # 何を確かめたのか分からなくなるので、この2種類だけ上限を広げる
    detail_max = 4000 if kind in ("sql_ok", "sql_ng") else 300
    rec = {"at": datetime.now().isoformat(timespec="seconds"),
           "user": g.user.username, "chat_id": chat_id, "turn": turn,
           "detail": str(body.get("detail") or "")[:detail_max], **facts}
    if kind in ("gap_confirm", "gap_dismiss"):
        # AIの申告はもう1行書かれている。ここはその申告に対する本人の返事。
        # 種別を引き継がないと、同じ文が別の束に分かれて二重に数えられる
        rec.update({"kind": "gap", "auto": False,
                    "gap_kind": str(body.get("gap_kind") or "").strip(),
                    "confirmed": kind == "gap_confirm"})
    else:
        rec["kind"] = kind
    # 同じ質問に同じ評価を何度も押せると、件数をいくらでも作れてしまう。
    # 「いちばん多い要望」はレポートの文面にも乗るので、ここで断つ。
    # 押し直し（気が変わった）は受けたいので、種類が違えば通す
    # 確かめてから足すまでを1つの鍵の中でやる（続けて2回押されても1件にする）
    if not usage.feedback_add(rec, once=True):
        return jsonify({"ok": True, "already": True})
    return jsonify({"ok": True})

# --- パーソナライズ（メニューの「マイロボット」の下。本文は1つのテキスト） -------

@bp_chat.get("/memory", endpoint="memory")
@login_required
def memory_page():
    return render_template("memory.html", memory=memory_payload(g.user))


@bp_chat.get("/api/memory")
@login_required
def memory_index():
    return jsonify({"ok": True, **memory_payload(g.user)})


@bp_chat.post("/api/memory/save")
@login_required
def memory_save():
    """本人が本文を直す。空にすれば全部消したのと同じ。"""
    body = _body()
    if not isinstance(body.get("text"), str):
        return jsonify({"error": "本文がありません。"}), 400
    # 画面を開いたあとに、AIの書き直し（回答のたびに裏で走る）で中身が変わって
    # いたら、そのまま保存させない。人の手入れでAIの追記が消えると、
    # 何が消えたのか誰にも分からない
    seen = body.get("updated_at")
    now_at = memory_payload(g.user).get("updated_at") or ""
    if isinstance(seen, str) and seen and seen != now_at:
        return jsonify({"error": "この画面を開いたあとに、覚えた内容が変わりました"
                                 "（会話から自動で追記されています）。"
                                 "読み直してから直してください。",
                        "stale": True, "updated_at": now_at}), 409
    memory_set_text(g.user, body["text"], force=True)
    return jsonify({"ok": True, **memory_payload(g.user)})


@bp_chat.post("/api/memory/clear")
@login_required
def memory_clear_all():
    memory_clear(g.user)
    return jsonify({"ok": True, **memory_payload(g.user)})


@bp_chat.post("/api/memory/toggle")
@login_required
def memory_toggle():
    """覚えるのをやめる／再開する。止めているあいだは、いまあるパーソナライズもAIに渡さない。"""
    on = _body().get("on")
    if not isinstance(on, bool):
        return jsonify({"error": "on は true / false で指定してください。"}), 400
    set_value(g.user, "memory_off", not on)
    return jsonify({"ok": True, **memory_payload(g.user)})


@bp_chat.post("/api/memory/profile")
@login_required
def memory_profile_save():
    """本人の情報（部・課・氏名・TEL・mail）を本人が登録する。AI の書き直しとは別の枠。"""
    body = _body()
    raw = body.get("profile") if isinstance(body.get("profile"), dict) else body
    try:
        memory_set_profile(g.user, raw)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, **memory_payload(g.user)})


# マイロボットの画面（メニューの「マイエージェント」の直下）。一覧・実行・改名・削除。
# 実行すると、その結果の会話が「いま開いている会話」になるので、画面はマイエージェントへ移る。
bp_robots = Blueprint("robots", __name__)


def _mail_allowed() -> list[str]:
    """管理者が「メール設定」で許可した宛先（画面の候補用）。重複を除き、大文字小文字を無視した順に並べる。"""
    seen: dict = {}
    for a in mailer.settings().allow_addresses or []:
        t = str(a or "").strip()
        if t and t.lower() not in seen:
            seen[t.lower()] = t
    return [seen[k] for k in sorted(seen)]


@bp_robots.get("/robots", endpoint="index")
@login_required
def robots_page():
    settings = robot_settings()
    return render_template("robots.html", robots=_robot_rows(g.user), settings=settings,
                           sched_vocab=_robot_sched_vocab(), scheduler_on=scheduler.is_running(),
                           mail_ready=not mailer.settings().problems(),
                           allowed_domains=mailer.allowed_domains_label(),
                           mail_allowed=_mail_allowed(),
                           interval_label=(_hours_label(settings["min_interval_hours"])
                                           if settings["min_interval_hours"] > 0 else ""))


# ==========================================================================
# ===== 元 web/catalog_bp.py
# データカタログ画面。テーブル/列の説明・用語集・結合(ER)・ツールを編集する。
# ==========================================================================
import inspect
import re
from pathlib import Path

from flask import Blueprint, g, jsonify, render_template, request

import advanced
import catalog
import catalog_history
import charts
import custom_tools
import db
import jobs
import llm
import sqlusage
import tools
import verify


bp_catalog = Blueprint("catalog", __name__)


@bp_catalog.errorhandler(FileNotFoundError)
def _db_missing(e: FileNotFoundError):
    """db.path_for が見つけられなかったとき。存在しないDB名を投げられても500にしない。"""
    return jsonify({"error": str(e)}), 400


@bp_catalog.errorhandler(catalog.MetaUnreadable)
def _meta_broken(e):
    """カタログのファイルが壊れているとき。保存させると全部消えるので断る。"""
    return jsonify({"error": str(e), "meta_broken": True}), 409


def _pick(name: str | None) -> Path | None:
    files = db.list_db_files()
    if not files:
        return None
    return next((f for f in files if f.name == name), files[0])


def _builtin_view(tool: dict) -> dict:
    """組み込みツールを画面で見られる形にする。

    AIに渡しているのは JSON Schema そのものなので、説明もパラメータも
    切らずに全部見せる。「AIがこのツールをどう理解しているか」が
    そのまま分かるようにするのが目的（説明の上書きを決める材料になる）。
    """
    fn = tool["function"]
    params = fn.get("parameters") or {}
    required = set(params.get("required") or [])
    return {
        "name": fn["name"],
        "description": fn.get("description") or "",
        # SQLを受け取るツールか（実行したSQLがチャットに表示される対象）
        "is_sql": fn["name"] in tools.SQL_TOOLS,
        "params": [{"name": k,
                    "type": (v or {}).get("type") or "",
                    "required": k in required,
                    "description": (v or {}).get("description") or "",
                    # 選択肢が決まっている引数は、そのまま候補を見せる
                    "enum": (v or {}).get("enum") or []}
                   for k, v in (params.get("properties") or {}).items()],
    }


def _tool_source(name: str) -> list[dict]:
    """組み込みツールが実際に何をしているかを、コードそのもので見せる。

    チャットで生成SQLを見せているのと同じ考え方で、「AIがこのツールを呼ぶと
    データに何が起きるか」を確かめられるようにする。
    統計系のツールは共通の入れ物でくるまれているので、中の呼び出しと
    その先の実装（advanced.py）まで辿って出す。
    """
    fn = tools._HANDLERS.get(name)
    if fn is None:
        return []

    out: list[dict] = []

    def add(target, label):
        try:
            src = inspect.getsource(target)
            where = f"{Path(inspect.getsourcefile(target)).name}:{inspect.getsourcelines(target)[1]}"
        except (OSError, TypeError):
            return
        out.append({"label": label, "where": where, "code": src})

    # _analysis_tool でくるまれたものは、中の呼び出し（どの分析を呼ぶか）を出す
    inner = None
    if fn.__name__ == "run" and fn.__closure__:
        cand = fn.__closure__[0].cell_contents
        if callable(cand):
            inner = cand
    add(inner or fn, "ツールの処理")

    # くるまれていた（＝短い委譲）ときだけ、委譲先の本体も見せる。
    # ふつうの関数まで辿ると、エラー処理で AnalysisError に触れているだけで
    # 例外クラスの定義を「実際の計算」と表示してしまう。
    if out and inner is not None:
        m = re.search(r"\b(advanced|business)\.(\w+)\(", out[0]["code"])
        if m:
            target = getattr(advanced, m.group(2), None)
            if inspect.isfunction(target):
                add(target, f"実際の計算 {m.group(1)}.{m.group(2)}()")
    return out


@bp_catalog.get("/api/catalog/builtin/source")
@admin_required
def builtin_source():
    """組み込みツールのコード。開いたときだけ取りに行く（全部で65KBあるため）。"""
    name = request.args.get("name") or ""
    if name not in tools._HANDLERS:
        return jsonify({"error": f"未知のツールです: {name}"}), 404
    return jsonify({"name": name, "parts": _tool_source(name)})


def _overview(path: Path) -> dict:
    profile = catalog.profile_db(path)
    meta = catalog.load_meta(path)
    cov = catalog.coverage(profile, meta)
    return {"profile": profile, "meta": meta, "coverage": cov,
            "drift": catalog.drift_warnings(profile, meta),
            # カタログのファイルが壊れて読めていない理由（読めていれば None）。
            # 出さないと「まだ何も書いていない」のと見分けがつかない
            "meta_broken": catalog.meta_broken(path)}


@bp_catalog.get("/catalog", endpoint="index")
@admin_required
def catalog_index():
    target = _pick(request.args.get("db"))
    if target is None:
        return render_template("catalog.html", target=None)
    ov = _overview(target)
    profile, meta = ov["profile"], ov["meta"]

    tables = []
    for tname, t in profile["tables"].items():
        tmeta = (meta.get("tables") or {}).get(tname) or {}
        mcols = tmeta.get("columns") or {}
        pk_cols, pk_src = catalog.effective_pk(profile, meta, tname)
        cols = []
        for c in t["columns"]:
            cm = mcols.get(c["name"]) or {}
            stat = (t.get("col_stats") or {}).get(c["name"]) or {}
            if "values" in stat:
                actual = ", ".join(str(v) for v in stat["values"][:12])
            elif "min" in stat:
                actual = f"{stat['min']} 〜 {stat['max']}"
            else:
                actual = ""
            cols.append({"name": c["name"], "type": c["type"], "pk": c["name"] in set(pk_cols),
                         "description": cm.get("description", ""),
                         "codes": cm.get("values") or {}, "actual": actual})
        tables.append({
            "name": tname, "rows": t.get("row_count"),
            "is_view": t.get("type") == "view",
            "description": tmeta.get("description", ""),
            "ai_draft": bool(tmeta.get("ai_draft")),
            "pk": pk_cols, "pk_src": pk_src,
            "columns": cols,
            "glossary": catalog.table_glossary(meta, tname),
            "sample_columns": t.get("sample_columns") or [],
            "sample_rows": (t.get("sample_rows") or [])[:5],
        })

    table_groups, grouped = table_groups_for(tables, catalog.db_groups(meta))

    return render_template(
        "catalog.html",
        target=target.name,
        coverage=ov["coverage"], drift=ov["drift"], tables=tables,
        table_groups=table_groups, grouped=grouped,
        examples_max=catalog.EXAMPLES_MAX,
        # 画面はこの3つを丸ごと置き換えて保存するので、開いたときの中身の印を
        # 渡しておく。保存時に送り返してもらい、変わっていたら断る
        stamps={k: catalog.section_stamp(meta, k)
                for k in ("glossary", "examples", "checks")},
        db_glossary=catalog.db_glossary(meta),
        examples=meta.get("examples") or [],
        checks=verify.normalize(meta.get("checks")),
        suggestions=_join_suggestions_merged(target, profile, meta),
        join_status=catalog.join_candidates_status(target, profile),
        er=_er_payload(target, profile, meta),
        # ツールはDBに紐づけずに作るので、一覧も全DB分を出す（組み込みと同じ扱い）
        # 「有効」を外したツールも並べる（並べないと、二度と有効に戻せない）
        custom=custom_tools.collect_everywhere(include_disabled=True),
        builtin=[_builtin_view(t) for t in tools.BUILTIN_TOOLS],
        chart_fields={t: list(charts.required_fields(t)) for t in charts.CHART_TYPES},
        builtin_overrides=meta.get("builtin_tools") or {},
        intervals=list(jobs.INTERVALS.keys()),
        llm_ready=llm.is_configured(),
        views=_views_payload(target),
        meta_broken=ov["meta_broken"],
    )


# =============================================================================
# ER図（キャンバス用のデータ）
# =============================================================================

def _er_payload(path: Path, profile: dict, meta: dict) -> dict:
    """ERキャンバス用ペイロード。実体は catalog.er_payload（チャットのツールと共用）。"""
    return catalog.er_payload(path, profile, meta)


def _alias_lookup(own_alias: str, own_profile: dict, own_meta: dict):
    """エイリアス → (profile, meta)。DBまたぎの関連を扱うのに要る。"""
    cache = {own_alias: (own_profile, own_meta)}

    def get(alias: str):
        if alias not in cache:
            p = next((f for f in db.list_db_files() if db.alias_for(f) == alias), None)
            cache[alias] = ((catalog.profile_db(p), catalog.load_meta(p)) if p
                            else (None, None))
        return cache[alias]
    return get


def _endpoint_error(ep: tuple, lookup) -> str | None:
    """関連の端点が実在するかを確かめる。DB名を含む3要素も受ける。"""
    alias, table, column = ep
    profile, _ = lookup(alias)
    if profile is None:
        return f"DB '{alias}' が見つかりません。"
    t = (profile.get("tables") or {}).get(table)
    if t is None:
        return f"{alias} にテーブル '{table}' がありません。"
    if column not in {c["name"] for c in t.get("columns", [])}:
        return f"{alias}.{table} に列 '{column}' がありません。"
    return None


def _ref(ep: tuple, own_alias: str) -> str:
    """保存する文字列。自DBなら 'table.col'、他DBなら 'alias.table.col'。"""
    return f"{ep[1]}.{ep[2]}" if ep[0] == own_alias else f"{ep[0]}.{ep[1]}.{ep[2]}"


@bp_catalog.get("/api/catalog/suggestions")
@admin_required
def catalog_suggestions():
    """結合候補（「結合を探す」で保存したものと、過去のSQL由来）。関連を足したり消したりするたびに
    画面が取り直す（読み込み時の一覧のままだと、消した関連が候補に
    戻らず、引いた関連の候補線が残って二重になる）。"""
    path = db.path_for(request.args.get("db") or "")
    profile = catalog.profile_db(path)
    meta = catalog.load_meta(path)
    return jsonify({"suggestions": _join_suggestions_merged(path, profile, meta)})


def _join_suggestions_merged(path, profile: dict, meta: dict) -> list[dict]:
    """ER図に出す候補。「結合を探す」で保存した候補と、過去のSQLで使われたのに未登録の結合。

    列名からの推測（〜_id の規約・同名の主キー・先頭200種類の値の重なり）は廃止した。大きな表では
    連番の ID に小さな整数がたまたま収まって雑な候補が混ざり、画面を開くたびに全列を読み直していたため。
    """
    saved = catalog.saved_join_suggestions(path, profile, meta) or []
    out, seen = [], set()
    # 同じ列ペアは1本だけにする（「結合を探す」で見つけた組が、過去のSQLでも
    # 使われていると2本重なって出て、同じ線を2回登録しようとしてしまう）。
    # 向きは問わない（子→親と親→子は同じ1本）
    for sg in saved + sqlusage.suggestions_for(db.alias_for(path), profile, meta):
        key = frozenset((str(sg.get("from") or ""), str(sg.get("to") or "")))
        if key in seen:
            continue
        seen.add(key)
        out.append(sg)
    return out


@bp_catalog.post("/api/catalog/joins/discover")
@admin_required
def joins_discover():
    """「結合を探す」を裏で始める。scope: all（全表）/ stale（定義が増えた・変わった表だけ）。"""
    body = _body()
    path = db.path_for(body.get("db") or "")
    profile = catalog.profile_db(path)
    meta = catalog.load_meta(path)
    st = catalog.join_candidates_status(path, profile)
    if st["running"]:
        return jsonify({"error": "いま調べている最中です。終わるまで待ってください。"}), 409
    scope = str(body.get("scope") or "all")
    tables = None if (scope != "stale" or not st["exists"]) else (st["new"] + st["changed"])
    if tables == []:
        return jsonify({"ok": True, "started": False, "message": "定義の変わった表はありません。"})
    started = catalog.start_discover(path, profile, meta, tables)
    if not started:
        return jsonify({"error": "いま調べている最中です。終わるまで待ってください。"}), 409
    print(f"[joins] 結合を探す: {'全表' if tables is None else str(len(tables)) + ' 表'}（{g.user.username}）")
    return jsonify({"ok": True, "started": True, "tables": tables})


@bp_catalog.get("/api/catalog/joins/status")
@admin_required
def joins_status():
    """保存した候補の状態（いつ・何件・定義の変わった表）と、いま調べている進み具合。"""
    path = db.path_for(request.args.get("db") or "")
    profile = catalog.profile_db(path)
    return jsonify({"ok": True, **catalog.join_candidates_status(path, profile),
                    "progress": dict(catalog._discover_state)})


@bp_catalog.post("/api/catalog/rename-table")
@admin_required
def api_rename_table():
    """テーブルの改名（まとまりの移動も同じ口）。カタログの記述は全部ついてくる。"""
    body = _body()
    path = db.path_for(body.get("db"))
    try:
        r = cleanup.rename_table(path, str(body.get("table") or ""),
                                 str(body.get("new_table") or ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except cleanup.RenameNotRolledBack as e:
        # 巻き戻しにも失敗している。「元に戻しました」と言うと、直す必要に気づけない
        return jsonify({"error": str(e), "needs_attention": True}), 500
    except Exception as e:
        return jsonify({"error": f"改名に失敗しました（元に戻しました）: {e}"}), 500
    print(f"[rename] {path.name}: {r['old']} → {r['new']}（{g.user.username}）")
    return jsonify({"ok": True, **r})


@bp_catalog.post("/api/catalog/rename-group")
@admin_required
def api_rename_group():
    """まとまりのキーを、配下の全テーブルごと改名する。"""
    body = _body()
    path = db.path_for(body.get("db"))
    try:
        r = cleanup.rename_group(path, str(body.get("group") or ""),
                                 str(body.get("new_group") or ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except cleanup.RenameNotRolledBack as e:
        # 途中の1表で巻き戻しにも失敗した。まとまりの途中まで名前が変わっている
        return jsonify({"error": str(e), "needs_attention": True}), 500
    except Exception as e:
        return jsonify({"error": f"改名に失敗しました: {e}"}), 500
    print(f"[rename] {path.name}: まとまり {body.get('group')} → "
          f"{body.get('new_group')}（{r['count']}表・{g.user.username}）")
    return jsonify({"ok": True, **r})


@bp_catalog.post("/api/catalog/relationship")
@admin_required
def relationship():
    """関連の追加・多重度変更・削除。ER図キャンバスから呼ばれる。"""
    body = _body()
    path = db.path_for(body.get("db"))
    meta = catalog.load_meta_for_edit(path)
    rels = meta.setdefault("relationships", [])
    action = body.get("action")
    alias = db.alias_for(path)

    # 関連の指定は2通り。ドラッグ直後は from_table/from_column、
    # 「元に戻す／やり直す」は保存済みの文字列 from/to（'table.col' や 'db.table.col'）で来る
    def _ep(side):
        raw = (str(body[side]) if body.get(side)
               else f"{body.get(side + '_table')}.{body.get(side + '_column')}")
        # 複合キーの '表.(列1, 列2)' も解ける形で受ける。ここを単一列専用の
        # parse_endpoint にしていたため、複合キーの線を消して「元に戻す」と
        # '(列1, 列2)' という名前の列を探しに行き、必ず失敗していた
        return catalog.parse_endpoint_cols(raw, alias)

    if action == "add":
        lookup = _alias_lookup(alias, catalog.profile_db(path), meta)
        # テーブル名は 'table' でも 'otherdb.table' でもよい（DBまたぎ）
        a, b = _ep("from"), _ep("to")
        if not a or not b:
            return jsonify({"error": "関連の指定が正しくありません。"}), 400
        if len(a[2]) > 1 or len(b[2]) > 1:
            # 複合キーの線をそのまま足す（消した線の「元に戻す」がここに来る）。
            # 向きの推定や「合流しますか」の相談は列が1本ずつのときの話なので通さず、
            # 渡された列の組をそのまま登録する
            if len(a[2]) != len(b[2]):
                return jsonify({"error": "関連の列の数が、両側で合っていません。"}), 400
            for ep in [(a[0], a[1], c) for c in a[2]] + [(b[0], b[1], c) for c in b[2]]:
                err = _endpoint_error(ep, lookup)
                if err:
                    return jsonify({"error": err}), 400
            if a[0] != alias and b[0] != alias:
                return jsonify({"error": "どちらか一方は、いま開いているDBのテーブルにしてください。"}), 400
            new = {"from": catalog.format_endpoint(a[0], a[1], a[2], alias),
                   "to": catalog.format_endpoint(b[0], b[1], b[2], alias),
                   "cardinality": catalog.card_norm(body.get("cardinality")) or catalog.CARD_DEFAULT}
            if any(r.get("from") == new["from"] and r.get("to") == new["to"] for r in rels):
                return jsonify({"error": "この関連はすでに登録されています。"}), 400
            rels.append(new)
            catalog.save_meta(path, meta)
            profile = catalog.profile_db(path)
            return jsonify({"ok": True, "added": new,
                            "er": _er_payload(path, profile, catalog.load_meta(path))})
        # ここから先は列が1本ずつの通常の関連。以降は (alias, 表, 列) の形で扱う
        a, b = (a[0], a[1], a[2][0]), (b[0], b[1], b[2][0])
        for ep in (a, b):
            err = _endpoint_error(ep, lookup)
            if err:
                return jsonify({"error": err}), 400
        if a == b:
            return jsonify({"error": "同じ列同士は関連にできません。"}), 400
        if a[0] != alias and b[0] != alias:
            return jsonify({"error": "どちらか一方は、いま開いているDBのテーブルにしてください。"}), 400

        # 向きを「子（外部キー側）→ 親（主キー側）」に揃えてから保存する。
        # ER図は矢印を描かないので、人はどちら向きにもドラッグする。
        # from/to は描画順ではなく参照の向きで、整合性チェックがこれに依存する。
        card_in = body.get("cardinality")
        if card_in and catalog.card_norm(card_in) is None:
            return jsonify({"error": "多重度の指定が正しくありません（例: 0..*:1）。"}), 400
        a, b, card = catalog.normalize_direction(a, b, card_in, lookup)

        # 同じ表ペアの既存の関連（複合キーとして合流できる相手）。向きが逆でも拾い、
        # 逆なら既存の向きに合わせる（1つの関連の中で向きが混ざらないように）
        same = []
        for i, r in enumerate(rels):
            pr = catalog.rel_pairs(r, alias)
            if not pr:
                continue
            if (pr[0], pr[1]) == ((a[0], a[1]), (b[0], b[1])):
                same.append((i, r))
            elif (pr[0], pr[1]) == ((b[0], b[1]), (a[0], a[1])):
                a, b = b, a
                card = catalog.CARD_DEFAULT if card == catalog.CARD_DEFAULT else catalog.card_flip(card)
                same.append((i, r))

        if a[0] != alias:
            # 子（from側）が他DBになった。その関連は相手のDBが持つべき
            return jsonify({"error":
                            f"この向きの関連は {a[0]} 側で登録してください"
                            f"（外部キーを持つのは {a[0]}.{a[1]} です）。"
                            "DBを切り替えてから、同じようにつないでください。"}), 400

        for _i, r in same:
            if (a[2], b[2]) in catalog.rel_pairs(r, alias)[2]:
                return jsonify({"error": "この関連はすでに登録されています。"}), 400

        mode = body.get("mode")
        if same and mode not in ("merge", "new"):
            # 既存の線に列を足して複合キーにするのか、独立した別の関連なのかは
            # 人にしか決められない。一度返して画面に選ばせる
            return jsonify({"ok": False, "ask": "merge_or_new",
                            "from": _ref(a, alias), "to": _ref(b, alias),
                            "cardinality": card,
                            "existing": [{"from": r.get("from"), "to": r.get("to"),
                                          "cardinality": catalog.card_norm(r.get("cardinality")) or catalog.CARD_DEFAULT,
                                          "pairs": [[fc, tc] for fc, tc
                                                    in catalog.rel_pairs(r, alias)[2]]}
                                         for _i, r in same]})

        # 結んでよい列か、実データを見て確かめる。
        #   block … 保存しない（値が全く重ならない等。JOINが成立しない線をAIに教えない）
        #   warn  … 理由を返して止める。人が確認して force=true で送り直せば保存する
        def _path_of(al):
            return next((f for f in db.list_db_files() if db.alias_for(f) == al), path)
        check = catalog.link_check(a, b, lookup, _path_of)
        if mode == "merge" and same:
            # 複合キーへの合流では「親が単独では一意でない」警告が的外れになり得る。
            # 合流後の列の組で一意なら、その警告を情報の行に置き換える
            tgt_pairs = catalog.rel_pairs(same[0][1], alias)[2] + [(a[2], b[2])]
            parent_cols = [p_[1] for p_ in tgt_pairs]
            if catalog.tuple_unique(_path_of(b[0]), b[1], parent_cols):
                kept = [i_ for i_ in check["issues"]
                        if "一意ではありません" not in str(i_.get("title", ""))]
                if len(kept) != len(check["issues"]):
                    kept.append({"level": "info", "title": "複合キーとして一意です",
                                 "detail": f"{b[1]} は ({', '.join(parent_cols)}) の組み合わせで"
                                           "1行が一意になるため、単独列の重複は問題ありません。"})
                check = {"level": ("block" if any(i_["level"] == "block" for i_ in kept)
                                   else "warn" if any(i_["level"] == "warn" for i_ in kept)
                                   else "ok"),
                         "issues": kept}
        if check["level"] == "block" or (check["level"] == "warn" and not body.get("force")):
            # 200 で返す: 画面の api() は非2xxだと本文を捨てて例外にするため
            return jsonify({"ok": False, "check": check,
                            "from": _ref(a, alias), "to": _ref(b, alias),
                            "cardinality": card, "mode": mode or ""})

        if mode == "merge" and same:
            tgt_i, tgt = same[0]
            if body.get("merge_from") and body.get("merge_to"):
                tgt_i, tgt = next(((i, r) for i, r in same
                                   if r.get("from") == body["merge_from"]
                                   and r.get("to") == body["merge_to"]), same[0])
            pr = catalog.rel_pairs(tgt, alias)
            pairs = pr[2] + [(a[2], b[2])]
            tgt["from"] = catalog.format_endpoint(a[0], a[1], [p_[0] for p_ in pairs], alias)
            tgt["to"] = catalog.format_endpoint(b[0], b[1], [p_[1] for p_ in pairs], alias)
            extra = {"merged": {"from": tgt["from"], "to": tgt["to"],
                                "cardinality": catalog.card_norm(tgt.get("cardinality")) or catalog.CARD_DEFAULT,
                                "pair": [a[2], b[2]],
                                # 画面の「元に戻す／やり直す」が同じ列ペアを付け外し
                                # できるよう、addで送り直せる形も返す
                                "add_body": {
                                    "from_table": a[1] if a[0] == alias else f"{a[0]}.{a[1]}",
                                    "from_column": a[2],
                                    "to_table": b[1] if b[0] == alias else f"{b[0]}.{b[1]}",
                                    "to_column": b[2]}}}
        else:
            new = {"from": _ref(a, alias), "to": _ref(b, alias), "cardinality": card}
            rels.append(new)
            extra = {"added": new}
    elif action in ("update", "delete"):
        # 位置（index）でも、保存済みの from/to 文字列でも指せる。
        # 「元に戻す」は index がずれるので from/to で来る
        if body.get("from") and body.get("to"):
            i = next((k for k, r in enumerate(rels)
                      if r.get("from") == body["from"] and r.get("to") == body["to"]), -1)
        else:
            try:
                i = int(body.get("index", -1))
            except (TypeError, ValueError):
                # 数字以外が来たら、素の500ではなく「指定が正しくありません」を返す
                return jsonify({"error": "関連の指定が正しくありません。"}), 400
        if not (0 <= i < len(rels)):
            return jsonify({"error": "この関連は既に削除されています。"}), 400
        if action == "delete":
            extra = {"removed": rels.pop(i)}
        else:
            # previous は正規形で返す（画面の「元に戻す」がそのまま送り返す。旧表記や空でも既定に戻せる）
            prev = catalog.card_norm(rels[i].get("cardinality")) or catalog.CARD_DEFAULT
            if body.get("cardinality") and catalog.card_norm(body.get("cardinality")) is None:
                return jsonify({"error": "多重度の指定が正しくありません（例: 0..*:1）。"}), 400
            rels[i]["cardinality"] = catalog.card_norm(body.get("cardinality")) or catalog.CARD_DEFAULT
            extra = {"updated": {**rels[i], "previous": prev}}
    elif action == "remove_pair":
        # 複合キーの関連から列ペアを1つ外す。残り1ペアなら単独形式へ、0なら関連ごと削除。
        # 探すのは「表の組が同じで、その列ペアを含む関連」。from/to の文字列は
        # 列を足し引きするたびに変わるので、文字列の完全一致では「元に戻す／やり直す」で
        # 見失う（同じ表ペアに複数の関連があっても、列ペアで一意に決まる）
        pair = [str(x) for x in (body.get("pair") or [])]
        fep = catalog.parse_endpoint_cols(body.get("from", ""), alias)
        tep = catalog.parse_endpoint_cols(body.get("to", ""), alias)
        if not fep or not tep or len(pair) != 2:
            return jsonify({"error": "列ペアの指定が正しくありません。"}), 400
        i, pr = -1, None
        for k, r in enumerate(rels):
            cand = catalog.rel_pairs(r, alias)
            if (cand and cand[0] == (fep[0], fep[1]) and cand[1] == (tep[0], tep[1])
                    and (pair[0], pair[1]) in cand[2]):
                i, pr = k, cand
                break
        if i < 0:
            return jsonify({"error": "この関連は既に変更されています。ページを更新してください。"}), 400
        pairs = [p_ for p_ in pr[2] if [p_[0], p_[1]] != pair]
        if pairs:
            (fa, ftb), (ta, ttb) = pr[0], pr[1]
            rels[i]["from"] = catalog.format_endpoint(fa, ftb, [p_[0] for p_ in pairs], alias)
            rels[i]["to"] = catalog.format_endpoint(ta, ttb, [p_[1] for p_ in pairs], alias)
            (fa2, ftb2), (ta2, ttb2) = pr[0], pr[1]
            extra = {"pair_removed": {"from": rels[i]["from"], "to": rels[i]["to"],
                                      "cardinality": catalog.card_norm(rels[i].get("cardinality")) or catalog.CARD_DEFAULT,
                                      "pair": pair,
                                      "add_body": {
                                          "from_table": ftb2 if fa2 == alias else f"{fa2}.{ftb2}",
                                          "from_column": pair[0],
                                          "to_table": ttb2 if ta2 == alias else f"{ta2}.{ttb2}",
                                          "to_column": pair[1]}}}
        else:
            extra = {"removed": rels.pop(i)}
    else:
        return jsonify({"error": "不正な操作です。"}), 400

    catalog.save_meta(path, meta)
    profile = catalog.profile_db(path)
    return jsonify({"ok": True, "er": _er_payload(path, profile, catalog.load_meta(path)), **extra})


@bp_catalog.get("/api/catalog/table-info", endpoint="table_info")
@login_required
def _w_table_info():
    """ER図でテーブルをクリックしたときの中身（概要・列・実値・サンプル行）。

    描画用のペイロードには入れていない（全テーブル分を持つと重い）ので、
    開いたときに取りに来る。チャットの読み取り専用ER図からも使うので、
    管理者に限らずログイン済みなら見られる（describe_table でAIに渡している
    情報と同じ範囲）。
    """
    alias = request.args.get("db") or ""
    tname = request.args.get("table") or ""
    path = next((f for f in db.list_db_files() if db.alias_for(f) == alias), None)
    if path is None:
        return jsonify({"error": f"DB '{alias}' が見つかりません。"}), 404
    profile, meta = catalog.profile_db(path), catalog.load_meta(path)
    t = (profile.get("tables") or {}).get(tname)
    if t is None:
        return jsonify({"error": f"テーブル '{tname}' が見つかりません。"}), 404
    tmeta = (meta.get("tables") or {}).get(tname) or {}
    mcols = tmeta.get("columns") or {}
    pk = set(catalog.effective_pk(profile, meta, tname)[0])
    cols = []
    for c in t.get("columns") or []:
        cm = mcols.get(c["name"]) or {}
        stat = (t.get("col_stats") or {}).get(c["name"]) or {}
        if "values" in stat:
            actual = ", ".join(str(v[0]) if isinstance(v, (list, tuple)) else str(v)
                               for v in stat["values"][:8])
        elif "min" in stat:
            actual = f"{stat['min']} 〜 {stat['max']}"
        else:
            actual = ""
        cols.append({"name": c["name"], "type": c.get("type") or "",
                     "pk": c["name"] in pk,
                     "description": cm.get("description") or "",
                     "codes": cm.get("values") or {}, "actual": actual})
    return jsonify({
        "db": path.name, "alias": alias, "table": tname,
        "rows": t.get("row_count"),
        "description": tmeta.get("description") or "",
        "ai_draft": bool(tmeta.get("ai_draft")),
        "columns": cols,
        "glossary": catalog.table_glossary(meta, tname),
        "sample_columns": t.get("sample_columns") or [],
        "sample_rows": jsonable((t.get("sample_rows") or [])[:5]),
    })


# --- ビュー（実体を持たない、名前を付けたSELECT）--------------------------------
#
# 「よく使う結合や絞り込み」に名前を付けて置いておく口。表と同じ規約（まとまり__名前）
# で作るので、登録するとテーブル一覧・ER図・チャットの表選択にそのまま出る。
# 説明や用語も表と同じように付けられる（カタログ側は名前で引くので追加実装が要らない）。

VIEW_PREVIEW_ROWS = 20


def _view_check_sql(sql: str) -> str:
    """ビューの定義として受け付けてよいSQLか。通らなければ ValueError。"""
    sql = str(sql or "").strip().rstrip(";").strip()
    if not sql:
        raise ValueError("SQLが空です。")
    db.validate_select(sql)          # SELECT専用ガード（書き込み・複数文を弾く）
    return sql


def view_used_data(path, sql: str, profile: dict | None = None, tmeta: dict | None = None) -> list[dict]:
    """このSQLが読む表と列（何のデータを使ったか）。説明はカタログから添える。

    SQLite のオーソライザは SELECT の下ごしらえ（prepare）の段階で「どの表のどの列を読むか」を
    1つずつ知らせてくる。EXPLAIN を付けて下ごしらえだけさせるので、データは読まず、重いSQLでもすぐ返る。
    ビューを使っていれば、そのビューが中で読む元の表まで出る（SQLite が展開して知らせる）。
    表名の大小の違い（SQLに 品質__CLAIMS と書かれていても）はカタログの綴りに寄せる。
    """
    sql = str(sql or "").strip().rstrip(";").strip()
    if not sql:
        return []
    reads: dict[str, list[str]] = {}

    def _rec(action, arg1, arg2, _db_name, _trigger):
        if action == sqlite3.SQLITE_READ and arg1 and not str(arg1).startswith("sqlite_"):
            cols = reads.setdefault(str(arg1), [])
            if arg2 and str(arg2) not in cols:
                cols.append(str(arg2))
        return sqlite3.SQLITE_OK

    conn = db.connect_scope([(str(path), db.alias_for(path))])
    try:
        conn.set_authorizer(_rec)
        conn.execute("EXPLAIN " + sql).fetchall()
    finally:
        conn.close()

    if profile is None:
        profile = catalog.profile_db(path)
    if tmeta is None:
        tmeta = catalog.load_meta(path).get("tables") or {}
    by_lower = {t.lower(): t for t in (profile.get("tables") or {})}
    out = []
    for raw, cols in reads.items():
        name = by_lower.get(raw.lower(), raw)
        info = (profile.get("tables") or {}).get(name) or {}
        col_by_lower = {c["name"].lower(): c["name"] for c in info.get("columns") or []}
        cmeta = (tmeta.get(name) or {}).get("columns") or {}
        columns = []
        for c in cols:
            cname = col_by_lower.get(c.lower(), c)
            if cname not in {x["name"] for x in columns}:
                columns.append({"name": cname,
                                "description": str((cmeta.get(cname) or {}).get("description") or "")})
        out.append({"name": name, "type": "view" if info.get("type") == "view" else "table",
                    "description": str((tmeta.get(name) or {}).get("description") or ""),
                    "columns": columns})
    return out


def _view_used_safe(path, sql: str, profile: dict | None = None, tmeta: dict | None = None) -> list[dict]:
    """使ったデータ。動かないSQL（元表が消えた等）なら空（本体の結果や一覧は止めない）。"""
    try:
        return view_used_data(path, sql, profile, tmeta)
    except Exception:
        return []


def _view_run(path, sql: str, limit: int = VIEW_PREVIEW_ROWS) -> dict:
    """定義SQLを実データで動かして、列と先頭数行と件数を返す。"""
    scope = [{"path": str(path), "alias": db.alias_for(path), "name": path.name}]
    cols, rows, _tr = db.run_select(sql, scope, max_rows=limit)
    total = None
    try:
        _c, crows, _t = db.run_select(
            f"SELECT COUNT(*) FROM ({sql})", scope, max_rows=1)
        total = crows[0][0] if crows else None
    except Exception:
        pass                          # 件数は付けられなくても本体は見せる
    return {"columns": cols, "rows": jsonable(rows), "total": total}


@bp_catalog.post("/api/catalog/view/preview")
@admin_required
def view_preview():
    """定義SQLを実データで動かして確かめる（保存はしない）。"""
    body = _body()
    try:
        path = db.path_for(body.get("db") or "")
        sql = _view_check_sql(body.get("sql"))
        return jsonify({"ok": True, "sql": sql, **_view_run(path, sql),
                        "used": _view_used_safe(path, sql)})
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@bp_catalog.post("/api/catalog/view/export")
@admin_required
def view_export():
    """定義SQLを実データで動かし、結果を全件 Excel にして渡す（保存はしない）。

    画面の「結果をExcelでダウンロード」。SQLを自分で書いた場合の確かめにもなる
    （先頭数行のプレビューも返す）。行数の上限はファイル出力と同じ。
    """
    body = _body()
    try:
        path = db.path_for(body.get("db") or "")
        sql = _view_check_sql(body.get("sql"))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    scope = [{"path": str(path), "alias": db.alias_for(path), "name": path.name}]
    cap = min(config.EXPORT_MAX_ROWS, 1_048_575)      # Excel の行数の上限
    try:
        cols, rows, truncated = db.run_select(sql, scope, max_rows=cap)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    name = str(body.get("name") or "").strip() or "view"
    filename = exports.safe_filename(name, "xlsx")      # 末尾に日時が付く
    data = excel.build_excel([{"name": name[:31], "columns": cols, "rows": rows,
                               "note": ("上限で切り詰めています。" if truncated else "")
                                       + f"SQL: {sql}"}])
    token = _fs_put(data, filename, exports.XLSX_MIME, g.user.username)
    return jsonify({"ok": True, "url": f"/api/file/{token}", "filename": filename,
                    "rows": len(rows), "truncated": bool(truncated),
                    "columns": cols, "preview": jsonable(rows[:VIEW_PREVIEW_ROWS]),
                    "used": _view_used_safe(path, sql)})


@bp_catalog.post("/api/catalog/view/explain")
@admin_required
def view_explain():
    """いま書いてあるSQLの日本語の解説をAIに書かせる（「SQLを自分で書く」で作ったとき用）。

    使ったデータ（表と列）も一緒に返す。AIには、そのSQLが読む表だけを見せる。
    """
    body = _body()
    try:
        path = db.path_for(body.get("db") or "")
        sql = _view_check_sql(body.get("sql"))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    if not llm.is_configured():
        return jsonify({"error": "AIが未設定です。「モデル設定」で接続先とAPIキーを設定してください。"}), 400
    try:
        _view_run(path, sql, limit=1)               # 動かないSQLの解説は書かせない
    except Exception as e:
        return jsonify({"error": f"このSQLは実データで動きませんでした: {e}"}), 400
    used = _view_used_safe(path, sql)
    try:
        text = llm.explain_sql(path, sql, tables=[u["name"] for u in used])
    except Exception as e:
        return jsonify({"error": f"AIの解説に失敗しました: {e}"}), 400
    return jsonify({"ok": True, "explanation": text, "used": used})


@bp_catalog.post("/api/catalog/view/draft")
@admin_required
def view_draft():
    """日本語の「欲しい一覧」から、AIにビューの下書きを起こさせる。

    起こしたらその場で実データに当て、失敗したらエラーを添えて1回だけ書き直させる。
    """
    body = _body()
    purpose = str(body.get("purpose") or "").strip()
    if not purpose:
        return jsonify({"error": "どんな一覧が欲しいかを書いてください。"}), 400
    if not llm.is_configured():
        return jsonify({"error": "AIが未設定です。「モデル設定」画面で接続先とAPIキーを設定してください。"}), 400
    try:
        path = db.path_for(body.get("db") or "")
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404

    draft, last_err = None, None
    for _attempt in range(2):
        try:
            draft = llm.draft_view(path, purpose, previous=draft, error=last_err)
        except Exception as e:
            return jsonify({"error": f"AIの下書きに失敗しました: {e}"}), 400
        # 「作らない方がよい」判断は、エラーではなく理由として画面へ返す
        if draft.get("ok") is False:
            return jsonify({"ok": False, "reason": draft.get("reason", "")})
        try:
            sql = _view_check_sql(draft.get("sql"))
            preview = _view_run(path, sql)
        except Exception as e:
            last_err = str(e)
            continue
        return jsonify({**draft, "ok": True, "sql": sql, **preview,
                        "used": _view_used_safe(path, sql)})
    return jsonify({"error": f"AIが書いたSQLが実データで通りませんでした: {last_err}",
                    "sql": (draft or {}).get("sql", "")}), 400


@bp_catalog.post("/api/catalog/view")
@admin_required
def view_save():
    """ビューの新規作成・作り直し。説明もカタログに書く。"""
    body = _body()
    try:
        path = db.path_for(body.get("db") or "")
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404

    name = importer.safe_name(str(body.get("name") or ""), table=True)
    old = str(body.get("old_name") or "").strip()
    if "__" not in name.strip("_"):
        return jsonify({"error": "名前は「まとまり__名前」の形にしてください。"}), 400
    try:
        sql = _view_check_sql(body.get("sql"))
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    profile = catalog.profile_db(path)
    existing = profile.get("tables", {}).get(name)
    if existing and existing.get("type") != "view" and name != old:
        return jsonify({"error": f"'{name}' は既にテーブルとして存在します。"}), 400

    # 改名は「旧名が本当にビューのとき」だけ許す。ここを通さないと
    # old に実テーブル名を入れられて、実表を改名・削除できてしまう
    if old and old != name and old not in {v["name"] for v in importer.list_views(path)}:
        return jsonify({"error": f"'{old}' はビューではありません。改名できるのはビューだけです。"}), 400

    # 新規作成のつもりで既存ビューの名前を入れたときは、黙って差し替えない。
    # 画面が overwrite を明示したときだけ上書きする（実テーブルとの衝突は上で拒否済み）。
    if existing and name != old and not body.get("overwrite"):
        return jsonify({"error": f"ビュー '{name}' は既にあります。"
                                 f"作り直すときは、そのビューを開いてから保存してください。",
                        "exists": True}), 409

    try:
        _view_run(path, sql, limit=1)     # 保存前に必ず動かす
    except Exception as e:
        return jsonify({"error": f"このSQLは実データで動きませんでした: {e}"}), 400

    # 作り直しのとき、前の定義SQL。解説が付いてこなければ「SQLが変わったか」で残すか決める
    prev_name = old or (name if existing else "")
    try:
        prev_sql = importer.view_body(path, prev_name) if prev_name else ""
    except Exception:
        prev_sql = ""

    try:
        # 改名は表と同じ経路に通す。説明だけでなく、関連・ER配置・例文・用語・
        # 検算・まとまりメモ・利用者の「対象から外した表」まで一緒に付け替わる。
        # （ここを自前で書いていたときは、説明以外が旧名のまま取り残されていた）
        if old and old != name:
            if existing:
                # 上書き先の名前には既に別のビューがある。改名は名前の重複を
                # 断るので、先に上書き先を片づけてから名前を空ける
                importer.drop_table(path, name)
                cleanup.clean_table(path, name, drop_jobs=False)
            # 先に「旧名のまま」新しいSQLを入れてから改名する。こうすると、
            # 改名が途中で失敗しても「旧名＋新しいSQL」で止まるだけで、
            # 「新しい名前なのに中身は古いSQL」という分かりにくい状態にならない
            importer.create_view(path, old, sql, replace=True)
            cleanup.rename_table(path, old, name)
        else:
            importer.create_view(path, name, sql, replace=bool(existing))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    # 説明はカタログ（表と同じ置き場）に書く。旧名からの引き継ぎは
    # rename_table が済ませているので、ここでは書き足すだけ
    meta = catalog.load_meta_for_edit(path)
    tmeta = meta.setdefault("tables", {})
    desc = str(body.get("description") or "").strip()
    entry = tmeta.setdefault(name, {})
    if desc:
        entry["description"] = desc
        entry.pop("ai_draft", None)
    # 「このSQLがしていること」（AIの解説）。登録後も読めるように一緒に残す。
    # 解説なしで SQL だけ変わったら、前の解説は当てはまらないので外す
    if "explanation" in body:
        text = str(body.get("explanation") or "").strip()
        if text:
            entry["explanation"] = text
        elif prev_sql.strip().rstrip(";").strip() != sql:
            entry.pop("explanation", None)
    catalog.save_meta(path, meta)
    # 一覧を更新する（重い「値の分布」は、作り直したこのビューだけ数え直す）
    catalog.refresh_profile(path, name)

    print(f"[view] {path.name} のビュー {name} を保存しました（{g.user.username}）")
    # 用語集・例文・検算の印も返す。返さないと、開いたままのカタログ画面からの
    # 次の保存が「別の場所で変わりました」で拒まれ、書きかけが失われる
    return jsonify({"ok": True, "name": name, "views": _views_payload(path),
                    "stamps": _stamps_of(path)})


@bp_catalog.post("/api/catalog/view/delete")
@admin_required
def view_delete():
    """ビューを消して、カタログに残る参照も片づける（表の削除と同じ扱い）。"""
    body = _body()
    try:
        path = db.path_for(body.get("db") or "")
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    name = str(body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "ビュー名がありません。"}), 400
    if name not in {v["name"] for v in importer.list_views(path)}:
        return jsonify({"error": f"ビュー '{name}' が見つかりません。"}), 404
    using = cleanup.views_using(path, name)
    if using and not body.get("force"):
        return jsonify({
            "error": f"ビュー '{name}' を次のビューが使っています: {'、'.join(using)}。"
                     "このまま消すとそれらは動かなくなり、"
                     "さらにこのDBでは表の改名が一切できなくなります。"
                     "先にそちらを直すか削除してください。",
            "broken_views": using}), 409
    importer.drop_table(path, name)
    # ビューはもう消えている。後片づけの失敗を素の500にすると「消えていない」と
    # 誤解されるので、片づけだけの失敗として伝える
    warn = None
    try:
        done = cleanup.clean_table(path, name, drop_jobs=False)
    except Exception as e:
        print(f"[view] {name} は削除しましたが、後片づけで失敗しました: {e}")
        done, warn = {}, (f"ビューは削除しました。ただし、カタログなどの後片づけだけが"
                          f"できませんでした（{e}）。カタログに残った「{name}」の記述を"
                          "手で消してください。")
    # 一覧からの取り下げは clean_table の中で済んでいる
    print(f"[view] {path.name} のビュー {name} を削除しました（{g.user.username}）")
    # 掃除で用語集・例文・検算が変わっていることがある。新しい印を返さないと、
    # 開いたままの画面からの次の保存が「別の場所で変わりました」で拒まれる
    return jsonify({"ok": True, "groups": cleanup.summarize(done),
                    "warning": warn, "stamps": _stamps_of(path),
                    "views": _views_payload(path)})


def _views_payload(path) -> list:
    """画面に渡すビューの一覧（定義SQL・説明・列数・行数つき）。"""
    profile = catalog.profile_db(path)
    meta = catalog.load_meta(path)
    tmeta = meta.get("tables") or {}
    out = []
    for v in importer.list_views(path):
        t = (profile.get("tables") or {}).get(v["name"]) or {}
        sql = importer.view_body(path, v["name"])
        out.append({
            "name": v["name"],
            "sql": sql,
            "description": (tmeta.get(v["name"]) or {}).get("description", ""),
            "explanation": (tmeta.get(v["name"]) or {}).get("explanation", ""),
            "used": _view_used_safe(path, sql, profile, tmeta),
            "columns": [c["name"] for c in t.get("columns", [])],
            "rows": t.get("row_count"),
            "error": t.get("error") or "",
        })
    return out


# --- マイロボットの決めごと（管理者メニューのタブ） ---------------------------------

def _robot_overview() -> list[dict]:
    """利用者ごとのマイロボット（管理者の画面用）。件数・最後の実行と、各ロボットの登録内容の詳細。"""
    out = []
    try:
        dirs = [d for d in config.USER_META_DIR.iterdir() if d.is_dir()]
    except OSError:
        return out
    settings = robot_settings()
    try:
        import mailer
        mail = mailer.settings()               # 知らせ先の確認に使う（全員分で1回だけ読む）
    except Exception:
        mail = None
    for d in sorted(dirs):
        p = d / "robots.json"
        if not p.exists():
            continue
        data = _read_json(p)
        items = [r for r in ((data.get("robots") if isinstance(data, dict) else None) or [])
                 if isinstance(r, dict) and r.get("id")]
        if not items:
            continue
        rows = [_robot_row(r, settings, mail) for r in items]
        out.append({"user": d.name,
                    "display_name": next((str((r.get("owner") or {}).get("display_name") or "")
                                          for r in items if (r.get("owner") or {}).get("display_name")), ""),
                    "count": len(items),
                    "scheduled": sum(1 for r in rows if r["schedule"]["interval_minutes"] > 0),
                    "last_run": max((str(r.get("last_run") or "") for r in items), default=""),
                    "robots": rows})
    return out


@bp_catalog.get("/catalog/robots", endpoint="robot_settings")
@admin_required
def robot_settings_page():
    return render_template("robot_settings.html", settings=robot_settings(),
                           defaults=_robot_setting_defaults(), ranges=ROBOT_SETTING_RANGES,
                           note=robot_settings_note(), overview=_robot_overview(),
                           # 「管理者として試す」: 宛先の候補と既定（メール設定の「警告を知らせる管理者」の先頭）
                           mail_allowed=_mail_allowed(),
                           test_mail_default=next((str(a) for a in (mailer.settings().alert_to or []) if str(a).strip()), ""))


def robot_admin_stop(dir_name: str, rid: str) -> dict | None:
    """管理者が、他の利用者のロボットの定期実行と自動送信を止める（中身は変えない）。無ければ None。"""
    key = "".join(c if (c.isalnum() or c in "-_.@") else "_" for c in str(dir_name))[:64]
    if not key or key.startswith(".") or key != str(dir_name):
        return None
    user = auth.User(username=key)
    with _robots_lock:
        data, broken = _robots_raw(user)
        if broken:
            raise ValueError(_ROBOTS_BROKEN)
        items = [r for r in data["robots"] if isinstance(r, dict) and r.get("id")]
        robot = next((r for r in items if r.get("id") == rid), None)
        if robot is None:
            return None
        sch = _robot_schedule_norm(robot)
        sch["enabled"] = False
        robot["schedule"] = {k: sch[k] for k in _SCHEDULE_KEYS}
        robot["mail_auto"] = False
        robot["updated_at"] = chats.now()
        _robots_write(user, items, _robots_ledger(data))
        return robot




def stop_robots_of(username: str) -> list[str]:
    """その利用者の定期実行と自動送信を全部止める（手順は消さない）。止めた名前を返す。

    退職などでアカウントを消したとき、data/users/ に残ったロボットが動き続けないように。
    """
    user = auth.User(username=str(username or ""))
    with _robots_lock:
        data, broken = _robots_raw(user)
        if broken:
            print("[robot] 保存ファイルが読めないので、止められませんでした。")
            return []
        items = [r for r in data["robots"] if isinstance(r, dict) and r.get("id")]
        names = []
        for r in items:
            sch = _robot_schedule_norm(r)
            if not sch["enabled"] and not r.get("mail_auto"):
                continue
            sch["enabled"] = False
            r["schedule"] = {k: sch[k] for k in _SCHEDULE_KEYS}
            r["mail_auto"] = False
            r["updated_at"] = chats.now()
            names.append(str(r.get("name") or ""))
        if names:
            _robots_write(user, items, _robots_ledger(data))
        return names


@bp_catalog.post("/api/catalog/robots/stop")
@admin_required
def robot_admin_stop_route():
    body = _body()
    try:
        robot = robot_admin_stop(str(body.get("user") or ""), str(body.get("id") or ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if robot is None:
        return jsonify({"error": "そのマイロボットが見つかりません。"}), 404
    print(f"[robot] 管理者が止めました: 「{robot.get('name')}」（{body.get('user')}）（{g.user.username}）")
    return jsonify({"ok": True, "name": robot.get("name")})


@bp_catalog.post("/api/catalog/robots/test")
@admin_required
def robot_admin_test_route():
    """他の利用者のロボットを管理者として試運転する。負荷（所要時間）とデータの確認用。"""
    body = _body()
    dir_name = str(body.get("user") or "")
    key = "".join(c if (c.isalnum() or c in "-_.@") else "_" for c in dir_name)[:64]
    if not key or key.startswith(".") or key != dir_name:
        return jsonify({"error": "そのマイロボットが見つかりません。"}), 404
    owner = auth.User(username=key)
    try:
        robot = next((r for r in robots_list(owner) if r.get("id") == str(body.get("id") or "")), None)
    except ValueError as e:
        return jsonify({"error": str(e)}), 409
    if robot is None:
        return jsonify({"error": "そのマイロボットが見つかりません。"}), 404
    has_mail = any(s.get("name") == "compose_email" for s in robot.get("steps") or [])
    try:
        mail_to = _robot_notify_check(body.get("mail_to")) if has_mail else []
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if has_mail and not mail_to:
        return jsonify({"error": "メールの手順があるので、試運転の宛先（管理者のアドレス）を入れてください。"}), 400
    missing = _robot_missing_tables(robot)
    if missing:
        return jsonify({"error": f"表 {'、'.join(missing)} が見つかりません（改名・削除された可能性）。"}), 400
    chat, ok, message = _robot_admin_test(g.user, key, robot, mail_to)
    if chat is None:
        return jsonify({"error": message}), 409
    if chat.get("id"):
        session["chat_id"] = chat["id"]           # 結果の会話をマイエージェントで開けるように
    print(f"[robot] 管理者の試運転 {'OK' if ok else 'NG'} 「{robot.get('name')}」（{key}）by {g.user.username}: {message[:80]}")
    return jsonify({"ok": True, "run_ok": ok, "message": message, "chat_id": chat.get("id"),
                    "title": chat.get("title", ""), "timings": chat.get("timings") or [],
                    "timings_text": _robot_timings_text(chat.get("timings") or [])})


# =============================================================================
# ===== 前提の地図（利用状況のタブ）
# パーソナライズを、利用者ごとではなく「行ごと」に横へ並べる。
#
# パーソナライズに溜まるのは「利用者が毎回言わないとAIに通じなかったこと」で、
# 個人単位では本人の設定にすぎない。横に並べると話が変わる。
# 2人以上が同じことを覚えていれば、それは個人の好みではなく組織の常識で、
# 用語集か表の説明に1度書けば全員に効く（＝カタログの穴の一覧になる）。
#
# 同じ言葉について別々のことを覚えている人がいれば、定義が揺れている。
# 放置すると、同じ名前の数字が会議で食い違う。
#
# 新しい記録は要らない。集計そのものは data/users/*/memory.yaml を読むだけ。
# =============================================================================
import re
import unicodedata

#: 「出力の好み」と読める語。アプリ自身が持つ出力の種類だけを見る
#: （業務の言葉は環境ごとに違うので入れない）。
_PREMISE_OUTPUT = ("excel", "エクセル", "csv", "グラフ", "図", "pdf", "word", "ワード",
                   "powerpoint", "パワポ", "スライド", "表で", "一覧で")
#: 「期間の既定」と読める語。
_PREMISE_PERIOD = ("先月", "今月", "前月", "昨年", "去年", "前年", "年度", "直近",
                   "今期", "前期", "四半期", "月次", "週次", "日次", "累計", "期間")
#: 並べても意味の無い行（空・見出しだけ）を落とすための最短の長さ。
_PREMISE_MIN = 4
#: 1つの表に並べる上限。多すぎると読まれない（usage.MAX_LIST と同じ考え方）。
_PREMISE_MAX = 60


#: 箇条書きの印。行をそろえるときと、元の行を出すときの両方で使う。
_PREMISE_BULLET = re.compile(r"^[-*・･●○◆■□\s]+")


def _premise_norm(line: str) -> str:
    """行をそろえる。箇条書きの印・全半角・空白の違いで別物にしないため。"""
    s = unicodedata.normalize("NFKC", str(line or "")).strip()
    s = _PREMISE_BULLET.sub("", s)
    s = re.sub(r"[。\.]+$", "", s)
    return re.sub(r"\s+", "", s).lower()


def _premise_lines() -> list[tuple]:
    """全利用者のパーソナライズを (ログインID, 元の行, そろえた行) に開く。"""
    out = []
    for row in _memory_overview():
        for raw in str(row.get("text") or "").splitlines():
            key = _premise_norm(raw)
            if len(key) < _PREMISE_MIN:
                continue
            out.append((row["user"], _PREMISE_BULLET.sub("", raw.strip()), key))
    return out


def _premise_vocab() -> list[str]:
    """カタログの言葉（表名・列名・用語）。長い順に返す（最長一致で当てるため）。"""
    words = set()
    for f in db.list_db_files():
        try:
            prof = catalog.profile_db(f)
            meta = catalog.load_meta(f)
        except Exception:
            continue        # 1つ読めないだけでタブ全体を落とさない
        for t, info in (prof.get("tables") or {}).items():
            words.add(t)
            words.update(str(c.get("name") or "") for c in (info.get("columns") or []))
            words.update(catalog.table_glossary(meta, t))
        words.update(catalog.db_glossary(meta))
    return sorted((w for w in words if len(str(w)) >= 2), key=lambda w: -len(w))


def _premise_hits(key: str, vocab: list) -> list:
    """その行に出てくるカタログの言葉。長い順に当てて、重なった短い語は取らない。

    「当たった文字列をつなげて含まれるか」で見てはいけない。
    「部署は営業、部署コードは4桁」のような行で、長い方に含まれるだけの
    短い語が、別の場所に独立して出ていても落ちてしまう。当たった区間で見る。
    """
    hits: list = []
    taken: list = []                 # 既に当たった区間 [(開始, 終了), ...]
    for w in vocab:
        low = str(w).lower()
        if not low:
            continue
        pos = 0
        while True:
            i = key.find(low, pos)
            if i < 0:
                break
            if not any(i < e and a < i + len(low) for a, e in taken):
                hits.append(str(w))
                taken.append((i, i + len(low)))
                break
            pos = i + 1
    return hits


def _premise_kind(key: str, hits: list) -> str:
    """その行が何の話かを、いちばん手が打ちやすい向き先で1つに決める。

    出力と期間を先に見る。カタログの語彙には「金額」「日付」のような
    どの環境にもある列名が入るので、表・用語を先に見ると
    「売上はExcelで出して」まで表の話に吸われ、既定の分布が空になる。
    """
    if any(w in key for w in _PREMISE_OUTPUT):
        return "出力の既定"
    if any(w in key for w in _PREMISE_PERIOD):
        return "期間の既定"
    if hits:
        return "表・用語の意味"
    return "その他"


def _premise_groups(lines: list) -> list[dict]:
    """同じことを言っている行をまとめる。

    そろえた文字列が一致するものを1つにし、そのあと
    「片方がもう片方を丸ごと含む」ものを吸収する（「部署は関西工場」と
    「うちの部署は関西工場」を別々に数えないため）。
    """
    by_key: dict = {}
    for user, raw, key in lines:
        g = by_key.setdefault(key, {"key": key, "text": raw, "users": []})
        if user not in g["users"]:
            g["users"].append(user)
    groups = sorted(by_key.values(), key=lambda g: -len(g["key"]))
    merged: list = []
    for g in groups:
        host = next((m for m in merged if g["key"] in m["key"]), None)
        if host is None:
            merged.append(g)
            continue
        for u in g["users"]:
            if u not in host["users"]:
                host["users"].append(u)
    return sorted(merged, key=lambda g: (-len(g["users"]), g["text"]))


def premises_report(user: str | None = None) -> dict:
    """前提の地図。戻り値の形は usage.analyze と同じ（画面とExcelが同じ入れ物で受ける）。

    user を指定すると、その人のぶんだけ。パーソナライズには「いつ書いたか」しか
    無いので、期間では絞らない。
    """
    everyone = [u for u in usage_users()
                if not user or u.lower() == str(user).lower()]
    lines = [x for x in _premise_lines()
             if not user or x[0].lower() == str(user).lower()]
    if not lines:
        return {"title": "前提の地図", "tables": [],
                "notes": ["パーソナライズにまだ何も書かれていません。"
                          "マイエージェントで質問して答えが返ると、AIがここに書き足します。"],
                "meta": {"lines": 0}}

    vocab = _premise_vocab()
    groups = _premise_groups(lines)
    writers = sorted({u for u, _, _ in lines})

    # (1) 2人以上が同じことを覚えている＝組織の常識。カタログに書けば全員に効く
    shared = [g for g in groups if len(g["users"]) >= 2]
    shared_rows = [(g["text"][:80], len(g["users"]), "、".join(g["users"]),
                    _premise_kind(g["key"], _premise_hits(g["key"], vocab)))
                   for g in shared[:_PREMISE_MAX]]

    # (2) 同じ言葉について、別々のことを覚えている＝定義が揺れている候補
    by_word: dict = {}
    for g in groups:
        for w in _premise_hits(g["key"], vocab):
            by_word.setdefault(w, []).append(g)
    clash_rows = []
    for w in sorted(by_word):
        gs = by_word[w]
        if len(gs) < 2:
            continue
        # 同じ人だけが書いている言葉は揺れではない（本人の中では一貫している）
        if len({u for g in gs for u in g["users"]}) < 2:
            continue
        for g in gs[:4]:
            clash_rows.append((w, "、".join(g["users"]), g["text"][:80]))

    # (3) 出力と期間の既定。多数派が分かれば、アプリの初期値を変える判断ができる
    dist_rows = []
    for kind, words in (("出力の既定", _PREMISE_OUTPUT), ("期間の既定", _PREMISE_PERIOD)):
        for g in groups:
            if any(x in g["key"] for x in words):
                dist_rows.append((kind, g["text"][:60], len(g["users"])))
    dist_rows.sort(key=lambda r: (r[0], -r[2]))

    tables = []
    if shared_rows:
        tables.append({"name": "みんなが覚えていること（2人以上）",
                       "columns": ["覚えている内容", "人数", "ログインID", "向き先"],
                       "rows": shared_rows, "chart": False})
    if clash_rows:
        tables.append({"name": "同じ言葉について食い違っている前提",
                       "columns": ["言葉", "ログインID", "覚えている内容"],
                       "rows": clash_rows[:_PREMISE_MAX], "chart": False})
    if dist_rows:
        tables.append({"name": "出力と期間の既定",
                       "columns": ["区分", "内容", "人数"], "rows": dist_rows[:_PREMISE_MAX],
                       "chart": False})
    tables.append({"name": "利用者ごとの行数", "columns": ["ログインID", "前提の行"],
                   "rows": sorted(((u, sum(1 for x, _, _ in lines if x == u)) for u in writers),
                                  key=lambda r: -r[1])})

    quiet = [u for u in everyone if u not in writers]
    notes = [f"前提の行は {len(lines)} 件（{len(groups)} 種類）。"
             f"書いている人は {len(writers)} 人です。"]
    if shared:
        notes.append(f"2人以上が同じことを覚えている行が {len(shared)} 件あります。"
                     "これは個人の好みではなく組織の常識なので、用語集か表の説明に1度書けば"
                     "全員に効きます（新しく入った人にも最初から効きます）。")
    else:
        notes.append("2人以上が同じことを覚えている行はまだありません。")
    if clash_rows:
        notes.append(f"同じ言葉について別々のことを覚えている組が "
                     f"{len({r[0] for r in clash_rows})} 語ぶんあります。"
                     "定義が揺れている候補です。用語集で決めると、数字の食い違いが止まります。")
    if quiet:
        notes.append(f"パーソナライズが空のままの人が {len(quiet)} 人います"
                     f"（{'、'.join(quiet[:5])}{' ほか' if len(quiet) > 5 else ''}）。"
                     "一度使って離れた可能性があります。「利用者」タブの最終利用と"
                     "合わせて見てください。")
    return {"title": "前提の地図", "tables": tables, "notes": notes,
            "meta": {"lines": len(lines), "groups": len(groups), "shared": len(shared),
                     "writers": len(writers)}}


# --- 定着したもの（「使われた機能」タブの下に足す） --------------------------------
# マイロボット・ユーザー定義ツール・ビュー・例文は、どれも
# 「これは私の定型業務だ」という宣言。用途を語る材料としては質問文より強い。
# 読むのに新しい記録もAIも要らない（登録されたものを数えるだけ）。

#: 直近の結果の言い方。カードの文言と合わせる。
_SETTLED_STATUS = {"ok": "成功", "error": "失敗", "running": "実行中", "": "まだ動いていない"}


def _settled_robots(user: str = "") -> list[tuple]:
    """マイロボットを1行ずつ。持ち主はログインID（あとで部署に引き直すため）。

    user を指定すると、その人のぶんだけ。ロボットには「いつ作ったか」しか
    無いので、期間では絞らない（絞ると定着しているものほど消えてしまう）。
    """
    rows = []
    try:
        dirs = [d for d in config.USER_META_DIR.iterdir() if d.is_dir()]
    except OSError:
        return rows
    for d in sorted(dirs):
        if user and d.name.lower() != str(user).lower():
            continue
        p = d / "robots.json"
        if not p.exists():
            continue
        data = _read_json(p)
        for r in ((data.get("robots") if isinstance(data, dict) else None) or []):
            if not (isinstance(r, dict) and r.get("id")):
                continue
            kinds = []
            for s in (r.get("steps") or []):
                label = TOOL_LABELS.get(s.get("name")) or str(s.get("name") or "")
                if label and label not in kinds:
                    kinds.append(label)
            sch = _robot_schedule_norm(r)
            rows.append((r.get("name") or "（無題）", d.name, "、".join(kinds),
                         _robot_schedule_label(sch),
                         _SETTLED_STATUS.get(str(r.get("last_status") or ""), "—"),
                         sch["interval_minutes"]))
    return rows


def _settled_tables(user: str = "") -> tuple:
    """(表のリスト, 所見のリスト)。使われた機能タブの下に足す。"""
    tables, notes = [], []

    rows = _settled_robots(user)
    if rows:
        tables.append({"name": "マイロボット（全利用者）",
                       "columns": ["名前", "持ち主（ログインID）", "手順", "定期実行", "直近"],
                       "rows": [r[:5] for r in rows], "chart": False})

    # 数えもの。組み込みで書けなかったものが、どれだけ足されたか
    try:
        customs = custom_tools.collect_everywhere()
    except Exception:
        customs = []
    views = []
    for f in db.list_db_files():
        try:
            views.extend(list_views(f))
        except Exception:
            continue
    ex = 0
    for f in db.list_db_files():
        ex += len(catalog.load_meta(f).get("examples") or [])
    scheduled = sum(1 for r in rows if r[5] > 0)
    counts = [("マイロボット", len(rows)), ("うち定期実行", scheduled),
              ("ユーザー定義ツール", len(customs)), ("ビュー", len(views)), ("例文", ex)]
    tables.append({"name": "定着したもの", "columns": ["種類", "件数"], "rows": counts})

    if rows:
        notes.append(f"マイロボットが {len(rows)} 件（うち定期実行 {scheduled} 件）。"
                     "登録された定型業務そのものなので、質問文より強く用途を語ります。")
    if customs or views:
        notes.append(f"ユーザー定義ツール {len(customs)} 件・ビュー {len(views)} 件。"
                     "組み込みの機能では書けなかった集計が、ここに溜まります。"
                     "似たものが増えていれば、組み込みに足す価値があります。")
    return tables, notes


def _usage_add_settled(res: dict, user: str = "") -> dict:
    """「使われた機能」の結果に、定着したものを足す（中身が core 側にあるため）。"""
    tables, notes = _settled_tables(user)
    return {**res, "tables": list(res.get("tables") or []) + tables,
            "notes": list(res.get("notes") or []) + notes}


# =============================================================================
# ===== 要望（利用状況のタブ）
# 「応えられなかった」「この答えは違う」を、多い順に並べて読む場所。
#
# 材料は data/feedback.jsonl の3つの入口:
#   利用者が押したもの / AIの申告（report_gap） / 0件で終わった文書検索（自動）
#
# 同じ趣旨のものは束ねて数える。1件ずつ並べても読まれないし、
# 「何人が何回言ったか」が分からないと、どれから手を付けるか決められない。
# =============================================================================

#: 要望の見出し。gap_kind をそのまま使う。
_REQ_LABELS = {"data": "データがほしい", "doc": "文書がほしい",
               "feature": "機能がほしい", "explain": "説明が足りない",
               "": "（種別なし）"}
#: 対応のボタンの代わりに、どこへ行けばよいかを1語で出す。
_REQ_NEXT = {"data": "取り込みを作る", "doc": "ナレッジベースに足す",
             "feature": "例文・ツールを足す", "explain": "用語集・表の説明に書く",
             "": "内容を読んで判断する"}
#: 質問文から言葉を切り出す。日本語は助詞がひらがななので、
#: 漢字・カタカナ・英数字の続きを拾うと、名詞の候補がだいたい取れる。
#: 形態素解析を入れるほどの精度は要らない（当たりを付けるための一覧なので）。
_WORD_RE = re.compile(r"[一-龯]{2,}|[ァ-ヶー]{2,}|[A-Za-z][A-Za-z0-9_]{1,}")
#: どの会社でも出る言葉。並べても手掛かりにならないので落とす。
_WORD_STOP = frozenset((
    "一覧", "件数", "合計", "平均", "最大", "最小", "教", "表示", "確認", "今月", "先月",
    "今年", "昨年", "今日", "昨日", "今週", "先週", "全部", "全体", "以上", "以下",
    "場合", "内容", "状況", "結果", "対象", "可能", "必要", "情報", "データ", "ファイル",
    "エクセル", "Excel", "CSV", "グラフ", "リスト", "ランキング", "トップ", "Top"))


def _req_words(questions: list, vocab: list) -> list[tuple]:
    """カタログのどの言葉にも当たらなかった語。(語, 回数, 人数, 代表質問) で返す。

    当たり判定は「カタログの語を含むか／カタログの語に含まれるか」の両方向で見る。
    片方向だけだと「受入検査結果」と「受入検査」がすれ違う。
    """
    low = [str(w).lower() for w in vocab]
    hits: dict = {}
    for who, q in questions:
        for w in set(_WORD_RE.findall(str(q or ""))):
            if w in _WORD_STOP or len(w) < 2:
                continue
            wl = w.lower()
            if any(wl in v or v in wl for v in low):
                continue
            h = hits.setdefault(w, {"n": 0, "users": set(), "q": q})
            h["n"] += 1
            if who:                      # 名前の無い記録は人数に数えない
                h["users"].add(who)
    return sorted(((w, h["n"], len(h["users"]), str(h["q"])[:60]) for w, h in hits.items()),
                  key=lambda r: (-r[2], -r[1], r[0]))


def _req_group(recs: list) -> list[dict]:
    """同じ趣旨のものを束ねる。前提の地図と同じ寄せ方（そろえて一致、次に包含）。"""
    by: dict = {}
    for r in recs:
        text = str(r.get("detail") or r.get("question") or "").strip()
        if not text:
            continue
        key = _premise_norm(text)
        if not key:
            continue
        g = by.setdefault((r.get("gap_kind") or "", key),
                          {"kind": r.get("gap_kind") or "", "key": key, "text": text,
                           "n": 0, "users": [], "last": "", "q": "", "confirmed": 0,
                           "kb": ""})
        g["n"] += 1
        u = str(r.get("user") or "")
        if u and u not in g["users"]:
            g["users"].append(u)
        at = str(r.get("at") or "")
        if at > g["last"]:
            g["last"] = at
        if not g["q"]:
            g["q"] = str(r.get("question") or "")
        if not g["kb"]:
            g["kb"] = str(r.get("kb") or "")     # 0件で終わったナレッジベース名
        if r.get("confirmed"):
            g["confirmed"] += 1
    groups = sorted(by.values(), key=lambda g: -len(g["key"]))
    merged: list = []
    for g in groups:
        host = next((m for m in merged
                     if m["kind"] == g["kind"] and g["key"] in m["key"]), None)
        if host is None:
            merged.append(g)
            continue
        host["n"] += g["n"]
        host["confirmed"] += g["confirmed"]
        host["last"] = max(host["last"], g["last"])
        host["kb"] = host["kb"] or g["kb"]
        for u in g["users"]:
            if u not in host["users"]:
                host["users"].append(u)
    return sorted(merged, key=lambda g: (-len(g["users"]), -g["n"]))


def requests_report(days: int | None = None, user: str | None = None) -> dict:
    """要望。戻り値の形は usage.analyze と同じ。"""
    recs = usage.feedback_read(days=days, user=user)
    # 本人が「伝えない」と言ったものは、AIの申告ごと外す。
    # 外さないと、画面では「伝えませんでした」と出るのに、要望には残り続ける
    dropped = {_premise_norm(str(r.get("detail") or ""))
               for r in recs if r.get("confirmed") is False}
    gaps = [r for r in recs
            if r.get("kind") == "gap" and r.get("confirmed") is not False
            and _premise_norm(str(r.get("detail") or "")) not in dropped]
    off = [r for r in recs if r.get("kind") == "off_target"]
    if not recs:
        return {"title": "要望", "tables": [],
                "notes": ["まだ記録がありません。"
                          "マイエージェントで「知りたいことと違う」が押されたとき、"
                          "AIが答えきれなかったとき、社内文書の検索が0件で終わったときに溜まります。"],
                "meta": {"records": 0}}

    tables, notes = [], []
    groups = _req_group(gaps + off)
    if groups:
        tables.append({"name": "言われたこと（多い順）", "chart": False,
                       "columns": ["種別", "内容", "件数", "本人が要ると言った",
                                   "言った人（ログインID）", "最終", "代表質問", "向き先"],
                       "rows": [(_REQ_LABELS.get(g["kind"], g["kind"]), g["text"][:80], g["n"],
                                 g["confirmed"],
                                 "、".join(g["users"][:6])
                                 + (" ほか" if len(g["users"]) > 6 else ""),
                                 g["last"][5:16].replace("T", " "),
                                 (g["q"][:50] + (f"／{g['kb']} を探して0件" if g["kb"] else "")),
                                 _REQ_NEXT.get(g["kind"], ""))
                                for g in groups[:MAX_REQ]]})
    # 種別ごとの数。どこから手を付けるかの目安
    kinds: dict = {}
    for g in groups:
        k = kinds.setdefault(g["kind"], {"groups": 0, "n": 0, "users": set()})
        k["groups"] += 1
        k["n"] += g["n"]
        k["users"] |= set(g["users"])
    if kinds:
        tables.append({"name": "種別ごと",
                       "columns": ["種別", "内容の数", "延べ件数", "人数", "向き先"],
                       "rows": [(_REQ_LABELS.get(k, k), v["groups"], v["n"], len(v["users"]),
                                 _REQ_NEXT.get(k, ""))
                                for k, v in sorted(kinds.items(),
                                                   key=lambda kv: -kv[1]["n"])]})

    # カタログに無い言葉。AIは要らない（カタログの語彙に当てるだけ）
    # 語彙を当てる母数は、上の表と同じ「要望として数えたもの」に揃える。
    # 全件から作ると、満足した質問の言葉まで「無い言葉」に並ぶ
    qs = [(str(r.get("user") or ""), str(r.get("question") or r.get("detail") or ""))
          for r in gaps + off]
    words = _req_words(qs, _premise_vocab())
    if words:
        tables.append({"name": "カタログに無い言葉", "chart": False,
                       "columns": ["言葉", "回数", "人数", "代表質問"],
                       "rows": words[:MAX_REQ]})

    auto = sum(1 for r in gaps if r.get("auto"))
    notes.append(f"記録は {len(recs)} 件。うち要望として数えたのは {len(gaps) + len(off)} 件"
                 f"（AIの申告と0件の検索が {auto} 件、利用者が押したものが "
                 f"{len(gaps) + len(off) - auto} 件）。"
                 + (f"本人が「伝えない」と言ったものを {len(dropped)} 種はずしています。"
                    if dropped else ""))
    if groups:
        top = groups[0]
        notes.append(f"いちばん多いのは「{top['text'][:40]}」で、"
                     f"{len(top['users'])} 人が計 {top['n']} 回。"
                     f"手当ては「{_REQ_NEXT.get(top['kind'], '')}」です。")
    if words:
        notes.append(f"カタログのどの言葉にも当たらない語が {len(words)} 種あります。"
                     "表を足すか、用語集に足すかの入口になります。"
                     "助詞で切っているだけなので、語の切れ目が変なものは読み飛ばしてください。")
    return {"title": "要望", "tables": tables, "notes": notes,
            "meta": {"records": len(recs), "groups": len(groups)}}


def _silent_failures(days: int | None, user: str | None) -> tuple:
    """黙った失敗。最後まで動いたのに答えが違ったもの。

    いまの失敗タブが拾うのは例外で止まったものだけ。動いて違っていた方は
    どこにも残っていなかった。役に立って、しかも間違っている答えが、
    このアプリでいちばん怖いものなので、件数ではなく「直す場所」でまとめる。
    """
    recs = [r for r in usage.feedback_read(days=days, user=user)
            if r.get("kind") in ("wrong", "sql_ng")]
    if not recs:
        return [], []
    where: dict = {}
    for r in recs:
        names = [str(t) for t in (r.get("tables") or [])] or ["（表が分からない）"]
        for t in names:
            w = where.setdefault(t, {"n": 0, "users": set(), "detail": ""})
            w["n"] += 1
            if str(r.get("user") or ""):     # 名前の無い記録は人数に数えない
                w["users"].add(str(r["user"]))
            if not w["detail"] and r.get("detail"):
                w["detail"] = str(r["detail"])[:60]
    rows = [(t, v["n"], len(v["users"]), v["detail"])
            for t, v in sorted(where.items(), key=lambda kv: -kv[1]["n"])]
    detail = [(str(r.get("at") or "")[5:16].replace("T", " "), str(r.get("user") or ""),
               str(r.get("question") or "")[:40], str(r.get("detail") or "")[:60])
              for r in recs[-MAX_REQ:]]
    tables = [{"name": "黙った失敗（動いたのに答えが違った）", "chart": False,
               "columns": ["直す場所（表）", "件数", "人数", "言われた内容"], "rows": rows},
              {"name": f"黙った失敗の明細（最大{MAX_REQ}件）", "chart": False,
               "columns": ["日時", "利用者", "質問", "内容"], "rows": detail}]
    notes = [f"黙った失敗が {len(recs)} 件あります。例外で止まったものとは別で、"
             "最後まで動いたのに答えが違ったものです。"
             "件数ではなく、直す場所（表）でまとめています。"
             "同じ表に集まっていれば、その表の列の意味か結合を直せば止まります。"]
    return tables, notes


def _usage_add_silent(res: dict, days, user) -> dict:
    tables, notes = _silent_failures(days, user)
    if not tables:
        return res
    return {**res, "tables": list(res.get("tables") or []) + tables,
            "notes": list(res.get("notes") or []) + notes}



# =============================================================================
# ===== 利用状況レポート（AIに1回だけ書かせる）
# 数字はコードが出し、AIには言葉だけ書かせる。新しい数字は作らせない。
#
# 材料のうち、パーソナライズ（1人2,000字が上限）とマイロボット（1人5件が既定）は
# 丸ごと渡せる。会話ログだけは量に上限が無いので、集計した数字だけを渡す。
#
# 押したときだけ呼ぶ。画面を開いただけでは呼ばない（費用が読めなくなるため）。
# =============================================================================

REPORT_DIR_NAME = "usage_reports"
#: 材料に載せる各集計の行数の上限。多すぎると1回の呼び出しに入らない。
_REPORT_ROWS = 25
#: 材料ぜんぶの文字数の上限。表の数・利用者の数で際限なく伸びるので、
#: ここで頭を止める。超えたら後ろの集計から落として、その旨を材料に書く。
_REPORT_CHARS = 60000


def _report_dir() -> Path:
    d = Path(config.DATA_DIR) / REPORT_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _report_material(days: int | None, who: str) -> str:
    """AIに渡す材料。画面に出ているものと同じ数字だけを並べる。"""
    parts = []
    for method in ("summary", "users", "tools", "databases", "errors", "requests", "premises"):
        try:
            res = _usage_result(method, days or 0, who)
        except Exception as e:
            parts.append(f"## {method}\n（集計できませんでした: {e}）")
            continue
        lines = [f"## {res.get('title') or method}"]
        lines += [f"- {n}" for n in (res.get("notes") or [])]
        for t in (res.get("tables") or []):
            lines.append(f"### {t.get('title') or ''}")
            lines.append(" | ".join(str(c) for c in (t.get("columns") or [])))
            for row in (t.get("rows") or [])[:_REPORT_ROWS]:
                lines.append(" | ".join("" if v is None else str(v) for v in row))
        parts.append("\n".join(lines))
    out, used = [], 0
    for p in parts:
        if used + len(p) > _REPORT_CHARS:
            out.append("（材料が多いため、ここから先の集計は省きました）")
            break
        out.append(p)
        used += len(p) + 2
    return "\n\n".join(out)


#: Windows がデバイスとして扱う名前。ファイルにできない（CON.json も同じ扱い）。
_WIN_DEVICES = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)] + [f"LPT{i}" for i in range(1, 10)])


def _report_path(name: str) -> Path:
    """名前からファイル名を作る。使えない字を落とすので、別の名前が同じ
    ファイルに落ちることがある（「9月分」と「9月分（営業）」）。
    そのままだと前のレポートが黙って消えるので、中身の名前が違えば別名にする。
    """
    safe = "".join(c for c in str(name) if c.isalnum() or c in "-_")[:32] or "report"
    if safe.upper() in _WIN_DEVICES:
        safe = "_" + safe
    d = _report_dir()
    p = d / f"{safe}.json"
    for i in range(2, 100):
        cur = _read_json(p) if p.exists() else None
        if not isinstance(cur, dict) or str(cur.get("name") or "") == str(name):
            return p                      # 空いている、または同じ名前のレポート
        p = d / f"{safe}-{i}.json"
    return p


def report_list() -> list[dict]:
    """保存してあるレポートの一覧（作った日時の新しい順）。

    ファイル名の順ではない。「9月分」のような名前を付けた時点で、
    名前の順は作った順と関係がなくなるため。
    """
    out = []
    for p in sorted(_report_dir().glob("*.json")):
        data = _read_json(p)
        if isinstance(data, dict) and data.get("name"):
            out.append({"name": data["name"], "at": data.get("at") or "",
                        "by": data.get("by") or "", "days": data.get("days")})
    return sorted(out, key=lambda r: r["at"], reverse=True)


def report_load(name: str) -> dict | None:
    p = _report_path(name)
    if not p.exists():          # 無い名前を聞かれるのは普通のこと。ログに出さない
        return None
    data = _read_json(p)
    return data if isinstance(data, dict) and data.get("name") else None


def report_save(name: str, body: dict, days, who: str, by: str) -> dict:
    rec = {"name": name, "at": datetime.now().isoformat(timespec="seconds"),
           "by": by, "days": days, "user": who, "body": body}
    _write_json(_report_path(name), rec)
    return rec

# --- パーソナライズ（管理者メニューのタブ） -----------------------------------------

def _memory_overview() -> list[dict]:
    """利用者ごとのパーソナライズ（管理者の画面用）。本文そのもの・止めているか・最終更新。"""
    out = []
    try:
        dirs = [d for d in config.USER_META_DIR.iterdir() if d.is_dir()]
    except OSError:
        return out
    for d in sorted(dirs):
        user = auth.User(username=d.name)
        data, broken = _memory_raw(user)
        off = bool(load(user).get("memory_off"))
        if not data["text"] and not data["profile"] and not broken and not off:
            continue
        out.append({"user": d.name, "text": data["text"], "updated_at": data["updated_at"],
                    "profile": " / ".join(profile_lines(data["profile"])),
                    "on": not off, "broken": broken, "chars": len(data["text"])})
    return out


@bp_catalog.get("/catalog/memory", endpoint="memory_admin")
@admin_required
def memory_admin_page():
    return render_template("memory_admin.html", settings=memory_settings(),
                           defaults=_memory_setting_defaults(), ranges=MEMORY_SETTING_RANGES,
                           note=memory_settings_note(), models=list(models.available()),
                           overview=_memory_overview())


@bp_catalog.get("/api/catalog/memory-settings")
@admin_required
def memory_settings_get():
    return jsonify({"ok": True, "settings": memory_settings(), "defaults": _memory_setting_defaults(),
                    "ranges": MEMORY_SETTING_RANGES, "models": list(models.available()),
                    **memory_settings_note()})


@bp_catalog.post("/api/catalog/memory-settings")
@admin_required
def memory_settings_post():
    body = _body()
    if not any(k in body for k in ("enabled", "model", "max_chars")):
        return jsonify({"error": "変える内容がありません。"}), 400
    try:
        saved = save_memory_settings(body, g.user.username)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    print(f"[memory] 決めごとを保存: {saved}（{g.user.username}）")
    return jsonify({"ok": True, "settings": saved, **memory_settings_note()})


@bp_catalog.get("/catalog/display", endpoint="display_admin")
@admin_required
def display_admin_page():
    return render_template("display_admin.html", settings=chat_display(),
                           defaults=_chat_display_defaults(), labels=CHAT_DISPLAY_KEYS,
                           note=chat_display_note(),
                           contrib=catalog_contrib_users(), contrib_note=catalog_contrib_note(),
                           open_contrib=bool(config.CATALOG_OPEN_CONTRIB))


@bp_catalog.get("/api/catalog/contrib-users")
@admin_required
def contrib_users_get():
    return jsonify({"ok": True, "users": catalog_contrib_users(),
                    "open_contrib": bool(config.CATALOG_OPEN_CONTRIB), **catalog_contrib_note()})


@bp_catalog.post("/api/catalog/contrib-users")
@admin_required
def contrib_users_post():
    body = _body()
    if "users" not in body:
        return jsonify({"error": "ログインIDの一覧（users）がありません。"}), 400
    try:
        users = save_catalog_contrib(body["users"], g.user.username)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    print(f"[display] カタログに登録できる人を保存: {len(users)} 人（{g.user.username}）")
    return jsonify({"ok": True, "users": users, "open_contrib": bool(config.CATALOG_OPEN_CONTRIB),
                    **catalog_contrib_note()})


@bp_catalog.get("/api/catalog/chat-display")
@admin_required
def chat_display_get():
    return jsonify({"ok": True, "settings": chat_display(), "defaults": _chat_display_defaults(),
                    **chat_display_note()})


@bp_catalog.post("/api/catalog/chat-display")
@admin_required
def chat_display_post():
    body = _body()
    if not any(k in body for k in CHAT_DISPLAY_KEYS):
        return jsonify({"error": "変える内容がありません。"}), 400
    try:
        saved = save_chat_display(body, g.user.username)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    print(f"[display] 画面の決めごとを保存: {saved}（{g.user.username}）")
    return jsonify({"ok": True, "settings": saved, **chat_display_note()})


@bp_catalog.get("/api/catalog/robot-settings")
@admin_required
def robot_settings_get():
    return jsonify({"ok": True, "settings": robot_settings(), "defaults": _robot_setting_defaults(),
                    "ranges": ROBOT_SETTING_RANGES, **robot_settings_note()})


@bp_catalog.post("/api/catalog/robot-settings")
@admin_required
def robot_settings_post():
    body = _body()
    if not any(k in body for k in ROBOT_SETTING_RANGES):
        return jsonify({"error": "変える内容がありません。"}), 400
    try:
        saved = save_robot_settings(body, g.user.username)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    print(f"[robot] 決めごとを保存: {saved}（{g.user.username}）")
    return jsonify({"ok": True, "settings": saved, **robot_settings_note()})


@bp_catalog.post("/api/catalog/layout")
@admin_required
def save_layout():
    body = _body()
    path = db.path_for(body.get("db"))
    meta = catalog.load_meta_for_edit(path)
    incoming = body.get("layout") or {}
    if not isinstance(incoming, dict):
        return jsonify({"error": "配置の形式が正しくありません。"}), 400
    clean = {}
    alias = db.alias_for(path)
    names = catalog.object_names(path)     # 名前があるかだけの軽い確認
    skipped = 0
    for k, v in incoming.items():
        # いま無い表の置き場所は受け付けない。開いたままの古い画面や、改名前の
        # タブから送られてくると、存在しない表の座標が延々と溜まっていく
        ks = str(k).split(".")
        if len(ks) == 2 and ks[0] == alias and ks[1] not in names:
            skipped += 1
            continue
        # 1ノード = [x, y] の数値2つ。それ以外は受け付けない（保存すると以後ER図が読めなくなる）
        if not isinstance(v, (list, tuple)) or len(v) != 2:
            return jsonify({"error": f"配置の形式が正しくありません（{k}）。"}), 400
        try:
            clean[str(k)] = [int(round(float(v[0]))), int(round(float(v[1])))]
        except (TypeError, ValueError):
            return jsonify({"error": f"配置の座標が数値ではありません（{k}）。"}), 400
    if skipped:
        print(f"[er] いま無い表の配置 {skipped} 件は保存しませんでした（{path.name}）")
    meta["er_layout"] = {**(meta.get("er_layout") or {}), **clean}
    catalog.save_meta(path, meta)
    return jsonify({"ok": True, "skipped": skipped})


@bp_catalog.post("/api/catalog/primary-key")
@admin_required
def primary_key():
    body = _body()
    path = db.path_for(body.get("db"))
    # 書き換えるので load_meta_for_edit（控え）を使う。load_meta は共有キャッシュ
    # そのものなので、書き換えると保存前に他の画面・プロンプトへ漏れる
    table = str(body.get("table") or "").strip()
    if not table:
        return jsonify({"error": "テーブルが指定されていません。"}), 400
    profile = catalog.profile_db(path)
    # 無い表の主キーを受け取らない（消した表の設定だけが残らないように）
    if table not in profile["tables"]:
        return jsonify({"error": f"「{table}」は見つかりませんでした。"
                                 "消された・名前が変わった可能性があります。画面を読み直してください。"}), 400
    meta = catalog.load_meta_for_edit(path)
    tm = meta.setdefault("tables", {}).setdefault(table, {})
    declared = catalog.declared_pk(profile, table)
    cols = body.get("columns") or []
    if cols and cols != declared:
        tm["primary_key"] = cols
    else:
        tm.pop("primary_key", None)
    catalog.save_meta(path, meta)
    return jsonify({"ok": True, "er": _er_payload(path, profile, catalog.load_meta(path))})


# =============================================================================
# 保存系
# =============================================================================

@bp_catalog.post("/api/catalog/table")
@admin_required
def save_table():
    body = _body()
    path = db.path_for(body.get("db"))
    table = str(body.get("table") or "").strip()
    if not table:
        return jsonify({"error": "テーブルが指定されていません。"}), 400
    cols_in = body.get("columns") or {}
    if not isinstance(cols_in, dict):
        return jsonify({"error": "列の形式が正しくありません。"}), 400
    # 無い表の説明を受け取らない。受け取ると、消した表の説明だけがカタログに残り、
    # AIには「あるはずのデータ」として渡り続ける（開いたままの画面から保存されたときに起きる）
    if table not in catalog.profile_db(path)["tables"]:
        return jsonify({"error": f"「{table}」は見つかりませんでした。"
                                 "消された・名前が変わった可能性があります。画面を読み直してください。"}), 400
    meta = catalog.load_meta_for_edit(path)
    tables = meta.setdefault("tables", {})
    tm = tables.setdefault(table, {})
    tm["description"] = (body.get("description") or "").strip()
    cols = {}
    for name, c in cols_in.items():
        if not isinstance(c, dict):
            return jsonify({"error": f"列 '{name}' の形式が正しくありません。"}), 400
        entry = {}
        if (c.get("description") or "").strip():
            entry["description"] = c["description"].strip()
        if c.get("values"):
            entry["values"] = c["values"]
        if entry:
            cols[name] = entry
    if cols:
        tm["columns"] = cols
    else:
        tm.pop("columns", None)
    # 画面が「AIが埋めてから1文字も直さずに保存した」と言ってきたときだけ、
    # 「AI下書き・未確認」の印を残す（AIにも「AI推測・未確認」として渡る）。
    # 人が直した・書いたときは外す
    if body.get("ai_draft") is True:
        tm["ai_draft"] = True
    else:
        tm.pop("ai_draft", None)
    # explanation はビューの「このSQLがしていること」。説明を空にして保存しても消さない
    if not any(tm.get(k) for k in ("description", "columns", "primary_key", "glossary", "explanation")):
        tables.pop(table, None)
    catalog.save_meta(path, meta)
    return jsonify({"ok": True})


def _rows(body: dict, key: str):
    """本文の一覧（用語・例文・検算）を「辞書の並び」として受け取る。

    画面は必ずこの形で送るが、本文を手で作られると並びでないものが来る。
    そのまま回すと .get で落ちて英語の500ページになる。

    形が違うときは None を返す（空の並びとは区別する）。
    一覧の保存は全置換なので、形の違いを「空」として通すと、
    登録済みのものがまるごと消えてしまう。
    """
    v = body.get(key)
    if v is None:
        return []
    if not isinstance(v, list) or any(not isinstance(r, dict) for r in v):
        return None
    return v


def _stamps_of(path) -> dict:
    """いまの用語集・例文・検算の印。削除などで一覧が変わったとき、
    開いたままの画面に渡し直すために使う（渡さないと次の保存が409になる）。"""
    meta = catalog.load_meta(path)
    return {k: catalog.section_stamp(meta, k)
            for k in ("glossary", "examples", "checks")}


def _stale(body: dict, meta: dict, kind: str, label: str):
    """画面が持っていた印と、いまの中身がずれていたら 409 を返す。

    印が送られてこないとき（チャットからの登録など、一覧を置き換えない経路）は
    素通しする。置き換える画面だけが印を送る。
    """
    stamp = str(body.get("stamp") or "")
    if not stamp or stamp == catalog.section_stamp(meta, kind):
        return None
    return jsonify({
        "error": f"この画面を開いたあとに、別の場所で{label}が変わりました。"
                 f"画面を読み直してから保存してください"
                 f"（このまま保存すると、あとから足されたものが消えます）。",
        "stale": True}), 409


@bp_catalog.get("/api/catalog/history")
@admin_required
def catalog_changes():
    """用語集・例文の変更履歴（新しい順）。

    name（用語名／例文の質問文）を付ければその1件の版の並び、付けなければその種類の最近の変更。
    用語は table（置き場所。空は全体）でも絞る。例文は質問文が変わっても同じ例文を辿れるよう
    sql でも拾う。カタログ画面の「履歴」「最近の変更」が読む。
    """
    kind = str(request.args.get("kind") or "").strip()
    if kind not in ("glossary", "example"):
        return jsonify({"error": "kind は glossary か example を指定してください。"}), 400
    try:
        path = db.path_for(request.args.get("db"))
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 400
    name = request.args.get("name")
    table = request.args.get("table") if (kind == "glossary" and name is not None) else None
    try:
        limit = max(1, min(int(request.args.get("limit") or 200), 1000))
    except ValueError:
        limit = 200
    recs = catalog_history.read_changes(path.name, kind, name=name, table=table,
                                        sql=request.args.get("sql") or None, limit=limit)
    for r in recs:
        r["op_label"] = catalog_history.OPS.get(str(r.get("op") or ""), str(r.get("op") or ""))
    return jsonify({"changes": recs})


@bp_catalog.post("/api/catalog/glossary")
@admin_required
def save_glossary():
    body = _body()
    path = db.path_for(body.get("db"))
    meta = catalog.load_meta_for_edit(path)
    conflict = _stale(body, meta, "glossary", "用語集")
    if conflict:
        return conflict
    # 用語集の画面は、置き場所（全体・表ごと）をまとめて scopes で送ってくる。
    # 1か所ずつ送ると、途中で誰かがチャットから登録したときに残りが 409 で弾かれ、
    # 半分だけ保存された状態になる（印は用語集ぜんぶに1つなので避けられない）。
    # チャットからの登録は1か所だけなので、従来の terms / table でも受ける。
    if isinstance(body.get("scopes"), dict):
        groups = []
        known = set(catalog.profile_db(path)["tables"])
        for tname, rows in body["scopes"].items():
            r = _rows({"terms": rows}, "terms")
            if r is None:
                return jsonify({"error": "用語の形式が正しくありません。"}), 400
            # 無い表に用語を置かせない（消した・改名した表の用語だけが残らないように）
            if tname and str(tname) not in known:
                return jsonify({"error": f"「{tname}」は見つかりませんでした。"
                                         "消された・名前が変わった可能性があります。"
                                         "画面を読み直してください。", "stale": True}), 409
            groups.append((str(tname) or None, r))
    else:
        rows = _rows(body, "terms")
        if rows is None:
            return jsonify({"error": "用語の形式が正しくありません。"}), 400
        tname = body.get("table") or None
        # こちらの受け方（チャットからの1か所ずつの登録）にも同じ確認を入れる。
        # 無い表の用語を受けると、消えた・改名前の表名だけがカタログに残る
        if tname and str(tname) not in set(catalog.profile_db(path)["tables"]):
            return jsonify({"error": f"「{tname}」は見つかりませんでした。"
                                     "消された・名前が変わった可能性があります。"
                                     "画面を読み直してください。", "stale": True}), 409
        groups = [(str(tname) if tname else None, rows)]

    user = getattr(g.user, "username", None) or ""
    plans = []
    for tname, rows in groups:
        before_gl = (catalog.table_glossary(meta, tname) if tname
                     else catalog.db_glossary(meta))
        gl = {}
        for row in rows:
            term = (row.get("term") or "").strip()
            desc = (row.get("description") or "").strip()
            sql = (row.get("sql") or "").strip()
            if term and (desc or sql):
                # ロックの印は画面の鍵マークの状態で付け外し（前から掛かっていれば誰が・いつは引き継ぐ）
                gl[term] = catalog.with_lock({"description": desc, "sql": sql},
                                             bool(row.get("locked")), before_gl.get(term), user)
        # ロック中の用語を変える・消す保存は、全部をやめて断る（半分だけ保存しない）
        bad = catalog.lock_violation(before_gl, gl, "用語")
        if bad:
            return jsonify({"error": bad, "locked": True}), 409
        plans.append((tname, before_gl, gl))
    for tname, before_gl, gl in plans:
        if tname:
            catalog.set_table_glossary(meta, tname, gl)
        elif gl:
            meta["glossary"] = gl
        else:
            meta.pop("glossary", None)
    catalog.save_meta(path, meta)
    # 誰が何を変えたかを残す（チャットからの登録と同じ記録に揃える）。本体を書けてから残す。先に残すと、
    # 保存に失敗したとき「変えた」記録だけが履歴に出て、戻せない版が並ぶ（点検 2026-11-03）
    for tname, before_gl, gl in plans:
        _log_glossary_diff(path.name, tname, before_gl, gl)
    # 続けて保存できるよう、新しい印を返す（画面は次の保存でこれを送る）。
    # 保存した中身（ロックの誰が・いつを含む）も返し、画面がそのまま表示に使う
    return jsonify({"ok": True, "stamp": catalog.section_stamp(meta, "glossary"),
                    "saved": {(tname or ""): gl for tname, _b, gl in plans}})


def _sql_scope(sql: str, path: Path) -> list[dict]:
    """このSQLを実行するのに繋ぐべきDBを決める。

    例文も用語のSQL式も、チャットと同じように別DBのテーブルへ
    「demo_master.employees」の形で入ることがある（人事DBに社員の氏名は無く、
    マスタDB側にある、など）。編集中のDBだけを繋いで検証すると、
    実際には通るSQLが "no such table" で落ちてしまうので、
    式が名前を挙げているDBは一緒に繋ぐ。
    """
    alias = db.alias_for(path)
    scope = [{"path": str(path), "alias": alias}]
    for p in db.list_db_files():
        if p == path or len(scope) >= db.MAX_ATTACHED:
            continue
        a = db.alias_for(p)
        if a.lower() == alias.lower():
            continue
        if re.search(r'(?<![\w."])' + re.escape(a) + r'\s*\.', sql, re.IGNORECASE):
            scope.append({"path": str(p), "alias": a})
    return scope


def _entries_for(scope: list[dict], cache: dict) -> list[dict]:
    """結合定義を引くための材料（各DBのプロファイルとメタ）を揃える。

    「すべて検証」では同じDBを何度も見るので、1リクエストの間だけ控えておく。
    """
    entries = []
    for s in scope:
        if s["alias"] not in cache:
            p = Path(s["path"])
            cache[s["alias"]] = {"alias": s["alias"], "profile": catalog.profile_db(p),
                                 "meta": catalog.load_meta(p)}
        entries.append(cache[s["alias"]])
    return entries


def _tables_having_columns(sql: str, entries: list[dict]) -> list[tuple]:
    """テーブル名を書いていない式（例: minutes >= 60）から、使えるテーブルを探す。

    DB全体の用語は「どのテーブルの話か」を書かずに列名だけで書かれることが多い
    （統合前は置き場所のテーブルが自明だったため）。式に出てくる語を列名として
    持っているテーブルを探し、見つかればそれを土台に検証する。
    候補が複数あれば、列数が少ない＝より限定的なものを選ぶ。
    """
    # 'A' のような文字列リテラルの中身は列名ではない。先に伏せてから語を拾う
    bare = re.sub(r"'[^']*'|\"[^\"]*\"", " ", sql)
    words = {w.lower() for w in re.findall(r"\w+", bare)   # \w は日本語の列名も拾う
             if not w.isdigit()}
    words -= _SQL_WORDS
    if not words:
        return []
    hits = []
    for e in entries:
        for t, info in (e["profile"].get("tables") or {}).items():
            cols = {c["name"].lower() for c in (info.get("columns") or [])}
            if words <= cols:
                hits.append((len(cols), e["alias"], t))
    hits.sort()
    return [(a, t) for _, a, t in hits[:1]]


#: 列名と間違えやすいSQLの予約語。テーブル探しのときに無視する。
#: CAST(... AS REAL) の型名も列名ではないので入れておく（入れないと
#: 「real という列を持つ表」を探しに行き、表の自動推定が必ず外れる）
_SQL_WORDS = {"select", "from", "where", "and", "or", "not", "null", "is", "in",
              "like", "between", "case", "when", "then", "else", "end", "as",
              "count", "sum", "avg", "min", "max", "round", "cast", "distinct",
              "coalesce", "ifnull", "nullif", "strftime", "date", "julianday",
              "substr", "length", "trim", "upper", "lower", "replace", "abs",
              "integer", "int", "real", "float", "double", "numeric", "decimal",
              "text", "blob", "char", "varchar", "boolean", "datetime"}


def _referenced_tables(sql: str, entries: list[dict], own_alias: str) -> list[tuple]:
    """SQL式の中に出てくるテーブルを (エイリアス, テーブル名) で拾う。

    自DBの "attendances.overtime_min" という書き方と、DBをまたぐ
    "demo_master.employees.employee_id" という書き方の両方を見つける。
    長い名前から先に照合する（"emp" が "employees" に化けるのを防ぐ）。
    """
    found = []
    for e in entries:
        a = e["alias"]
        for t in sorted(e["profile"].get("tables") or {}, key=len, reverse=True):
            qualified = (r'(?<![\w."])' + re.escape(a) + r'\s*\.\s*'
                         + re.escape(t) + r'\s*\.')
            if re.search(qualified, sql, re.IGNORECASE):
                found.append((a, t))
            elif a == own_alias and re.search(
                    r'(?<![\w."])' + re.escape(t) + r'\s*\.', sql, re.IGNORECASE):
                found.append((a, t))
    return found


def _table_label(at: tuple, own_alias: str) -> str:
    """画面に出すテーブル名。別DBのものはどのDBか分かるようにする。"""
    return at[1] if at[0] == own_alias else f"{at[0]}.{at[1]}"


def _from_clause(tables: list[tuple], entries: list[dict]) -> tuple[str, bool]:
    """複数テーブルをつなぐ FROM句を組み立てる。

    tables: [(エイリアス, テーブル名), ...]
    カタログに結合定義があればそれで JOIN する。無ければ素直に並べる
    （直積になるが、SELECT専用・タイムアウトつきなので暴走はしない）。
    戻り値の2つ目は「全部つなげたか」。直積のときは件数の割合に意味が無いので、
    呼び出し側でその旨を添える。
    """
    def q(at):
        return f'{at[0]}."{at[1]}"'

    if len(tables) <= 1:
        return q(tables[0]), True

    edges = catalog.collect_edges(entries)
    joined, sql, all_linked = [tables[0]], q(tables[0]), True
    for t in tables[1:]:
        cond = None
        for e in edges:
            (fa, ft, fc), (ta, tt, tc) = e["from"], e["to"]
            pair = {(fa, ft), (ta, tt)}
            if t in pair and pair & set(joined) and (fa, ft) != (ta, tt):
                cond = f'{fa}."{ft}"."{fc}" = {ta}."{tt}"."{tc}"'
                break
        if cond:
            sql += f" JOIN {q(t)} ON {cond}"
        else:
            sql += f", {q(t)}"
            all_linked = False
        joined.append(t)
    return sql, all_linked


@bp_catalog.post("/api/catalog/glossary/verify")
@admin_required
def verify_glossary():
    """用語のSQL式を実データに当てて確かめる。

    テーブルを1つ選んでいればそのテーブルで、DB全体の用語なら式が触れている
    テーブルを式から読み取って組み立てる。結合定義があればJOINでつなぐ。
    """
    body = _body()
    path = db.path_for(body.get("db"))
    alias = db.alias_for(path)
    picked = body.get("table")
    cache: dict = {}

    out = []
    rows = _rows(body, "terms")
    if rows is None:
        return jsonify({"error": "用語の形式が正しくありません。"}), 400
    for row in rows:
        sql = (row.get("sql") or "").strip()
        term = row.get("term") or ""
        if not sql:
            out.append({"term": term, "verdict": "－", "detail": "SQL式が未入力"})
            continue

        # 式が別DBの名前を出していれば、そのDBも繋いだ上で確かめる
        scope = _sql_scope(sql, path)
        entries = _entries_for(scope, cache)
        # 置き場所のテーブルを土台にしつつ、式が名前を挙げているテーブルも足す。
        # 「MTBF = 稼働時間 ÷ アラーム件数」のように、1つの用語が
        # 隣のテーブルを見に行くことがあるため（置き場所だけでは列が足りない）。
        used = _referenced_tables(sql, entries, alias)
        if picked and (alias, picked) not in used:
            used.insert(0, (alias, picked))
        if not used:
            # テーブル名を書いていない式（DB全体の用語に多い）。
            # 列名を持つテーブルが見つかれば、それを土台に検証する
            used = _tables_having_columns(sql, entries)
        if not used:
            # どのテーブルにも触れていない式。定数などはそのまま評価できる
            try:
                _, rows, _ = db.run_select(f"SELECT {sql} AS v", scope, max_rows=1)
                out.append({"term": term, "verdict": "計算式",
                            "detail": f"計算結果: {rows[0][0]}",
                            "columns": ["計算結果"], "rows": [[str(rows[0][0])]]})
            except Exception as e:
                out.append({"term": term, "verdict": "エラー",
                            "detail": "テーブル名が見つかりません。"
                                      "「売上.金額」のようにテーブル名から書いてください。"
                                      f"（{str(e).splitlines()[0][:70]}）"})
            continue

        src, linked = _from_clause(used, entries)
        labels = [_table_label(t, alias) for t in used]
        note = f"／ 対象: {'、'.join(labels)}" if len(used) > 1 or not picked else ""
        if not linked:
            note += "（結合定義が無いため総当たりで数えています。"
            note += "「結合・ER図」で関連を登録すると正確になります）"
        try:
            _, rows, _ = db.run_select(
                f"SELECT COUNT(*) AS n, (SELECT COUNT(*) FROM {src}) AS total "
                f"FROM {src} WHERE {sql}", scope, max_rows=1)
            n, total = rows[0]
            pct = f"（{n / total * 100:.1f}%）" if total else ""
            hit = {"term": term, "verdict": "条件式",
                   "detail": f"該当 {n:,} 行 / 全 {total:,} 行{pct}{note}"}
            # 該当行の例も見せる（条件が意図どおりかは、行を見るのが一番早い）
            try:
                cols2, rows2, _ = db.run_select(
                    f"SELECT * FROM {src} WHERE {sql}", scope, max_rows=3)
                hit["columns"] = cols2
                hit["rows"] = [[None if v is None else str(v) for v in r] for r in rows2]
            except Exception:
                pass
            out.append(hit)
            continue
        except Exception as first:
            err = str(first).splitlines()[0][:120]
        try:
            _, rows, _ = db.run_select(f"SELECT {sql} AS v FROM {src}", scope, max_rows=1)
            out.append({"term": term, "verdict": "計算式",
                        "detail": f"計算結果の例: {rows[0][0]}{note}",
                        "columns": ["計算結果の例"], "rows": [[str(rows[0][0])]]})
        except Exception:
            out.append({"term": term, "verdict": "エラー", "detail": err})
    return jsonify({"results": out})


@bp_catalog.post("/api/catalog/examples/verify")
@admin_required
def verify_examples():
    """例文のSQLが実際に通るか確かめる。

    例文は「正しいと確認済みの例」としてAIに渡すので、通らないSQLが混ざると
    そのまま間違いを教えることになる。保存前にここで気づけるようにする。
    """
    body = _body()
    path = db.path_for(body.get("db"))
    out = []
    rows = _rows(body, "examples")
    if rows is None:
        return jsonify({"error": "例文の形式が正しくありません。"}), 400
    for row in rows:
        sql = (row.get("sql") or "").strip()
        q = (row.get("q") or "").strip()
        if not sql:
            out.append({"q": q, "verdict": "－", "detail": "SQLが未入力"})
            continue
        # 例文はDBをまたぐことがある（人事の勤怠 × マスタの社員、など）。
        # チャットと同じように、式が名前を挙げているDBを全部繋いで確かめる。
        scope = _sql_scope(sql, path)
        others = [s["alias"] for s in scope[1:]]
        cross = (f"／ {'、'.join(others)} も参照しています"
                 "（マイエージェントではこれらのDBも一緒に選ぶ必要があります）") if others else ""
        try:
            columns, rows, truncated = db.run_select(sql, scope, max_rows=5)
        except Exception as e:
            out.append({"q": q, "verdict": "エラー",
                        "detail": str(e).splitlines()[0][:160]})
            continue
        if not rows:
            out.append({"q": q, "verdict": "0行",
                        "detail": f"実行できましたが0行でした（列: {'、'.join(columns)}）。"
                                  f"抽出条件が厳しすぎないか確認してください。{cross}",
                        "columns": columns, "rows": []})
        else:
            more = "以上" if truncated else ""
            out.append({"q": q, "verdict": "OK",
                        "detail": f"{len(rows)}{more}行 取得（列: {'、'.join(columns)}）{cross}",
                        "columns": columns,
                        "rows": [[None if v is None else str(v) for v in r] for r in rows]})
    return jsonify({"results": out})


def _home_db(sql: str, preferred: Path | None = None) -> str:
    """このツール定義を置くDBファイルを決める。

    ツールはDBを選ばずに作るが、定義の置き場（どの .meta.yaml か）は
    1つに決めないといけない。SQLが最初に名指ししているDB＝主に見ているDBに置く。
    そのDBを消せばツールも一緒に片づく（cleanup.py の巻き添え掃除に乗る）。
    """
    if preferred is not None:
        return Path(preferred).name
    allscope = [{"path": str(p), "alias": db.alias_for(p), "name": p.name,
                 "tables": list((catalog.profile_db(p).get("tables") or {}).keys())}
                for p in db.list_db_files()]
    hits = dbs_in_sql(sql, allscope)
    if hits:
        return hits[0]["name"]
    files = db.list_db_files()
    return files[0].name if files else ""


def _sample_params(tool: dict, given: dict | None = None) -> dict:
    """試し実行に使う値。画面で入れた値 → AIが添えた例 → 型ごとの既定値、の順に採る。

    例を使うのは、日本語だけで作ったツールを人が確かめられるようにするため。
    空の値で流すと 0行 になり、「SQLが通った」ことしか分からない。実在する値を
    入れて実際の行を見せれば、SQLを読まなくても正しさを判断できる。

    それでも0行になることはある（条件が厳しいだけかもしれない）ので、
    0行は失敗にせず、そのことを画面に出す。
    """
    out = {}
    for p in (tool.get("parameters") or []):
        name = str(p.get("name") or "").strip()
        if not name:
            continue
        for v in ((given or {}).get(name), p.get("example")):
            if v not in (None, ""):
                out[name] = v
                break
        else:
            t = p.get("type") or "string"
            out[name] = 0 if t in ("integer", "number", "boolean") else ""
    return out


@bp_catalog.post("/api/catalog/tool/try")
@admin_required
def try_tool():
    """ツールのSQLを実データで動かして、出てくる列と先頭の行を返す。

    SQLを読めない人にも「何が出るか」で正しさを判断してもらうための口。
    実行は run_select を通すので SELECT 以外は動かない。
    """
    body = _body()
    path = db.path_for(body.get("db"))
    tool = body.get("tool") or {}
    errs = [e for e in custom_tools.validate_custom_tool(tool) if not e.startswith("'")]
    sql = str(tool.get("sql") or "").strip()
    if not sql:
        return jsonify({"ok": False, "error": "SQLがありません。"})
    try:
        params = custom_tools.coerce_params(tool, _sample_params(tool, body.get("values")))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)})

    scope = _sql_scope(sql, path)
    try:
        columns, rows, truncated = db.run_select(sql, scope, max_rows=8, params=params)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e).splitlines()[0][:200]})
    return jsonify({
        "ok": True, "columns": columns,
        "rows": [[jsonable(v) for v in r] for r in rows],
        "truncated": truncated, "problems": errs,
        "note": ("実行できましたが0行でした。抽出条件やパラメータの値を見直してください。"
                 if not rows else ""),
    })


@bp_catalog.post("/api/catalog/tool/draft", endpoint="draft_tool")
@admin_required
def _w_draft_tool():
    """日本語の「やりたいこと」から、ツールの下書きをAIに起こさせる。

    起こしたらその場で実データに当てて確かめ、失敗したらエラーを添えて
    もう一度だけ書き直させる。通らないSQLをそのまま画面に出さないため。
    """
    body = _body()
    # DBは指定させない。どのDBを使うかは、やりたいことを読んだAIが決める。
    # 特定のDBに限りたいときだけ db を渡せる。
    path = db.path_for(body.get("db")) if body.get("db") else None
    purpose = str(body.get("purpose") or "").strip()
    if not purpose:
        return jsonify({"error": "何をするツールかを書いてください。"}), 400
    if not llm.is_configured():
        return jsonify({"error": "LLMが未設定です。env の OPENAI_* を設定してください。"}), 400

    wanted = [str(x).strip() for x in (body.get("params") or []) if str(x).strip()]
    render = body.get("render") or "table"
    # AIが付けた名前が不正・重複でも、保存で突き返されるのはユーザーには
    # 意味不明（名前を入力していないので）。ここで必ず有効な名前に直す。
    # 無効にしているツールの名前も使用中（同じ名前で作ると上書きになる）
    taken = [t.get("name") for t in custom_tools.collect_everywhere(include_disabled=True)]
    tried = []
    draft, last_err = None, None
    for attempt in range(2):          # 1回目でだめならエラーを見せて書き直させる
        try:
            draft = llm.draft_tool(path, purpose, wanted, render,
                                   previous=draft, error=last_err)
        except Exception as e:
            return jsonify({"error": f"下書きに失敗しました: {e}"}), 500
        # 「作れない」判断は、エラーではなく理由として画面へ返す。
        # ただし1回目だけ。実行に失敗したあとの ok:false は、作れない判断ではなく
        # 技術的な失敗の言い換えなので、従来どおりの失敗として扱う
        if draft.get("ok") is False:
            if last_err is None:
                return jsonify({"ok": False, "refused": True,
                                "reason": draft.get("reason", "")})
            # 拒否オブジェクトには sql も name も無い。そのまま下書きとして
            # 返すと画面の編集欄が壊れるので、理由だけを残して下書きは捨てる
            last_err = str(draft.get("reason") or "")[:200]
            tried.append(last_err)
            draft = None
            break
        draft["name"] = custom_tools.custom_tool_safe_name(draft.get("name") or purpose, taken)
        sql = draft.get("sql") or ""
        if not sql:
            last_err = "SQLが空でした。"
            tried.append(last_err)
            continue
        try:
            params = custom_tools.coerce_params(draft, _sample_params(draft))
            if path:
                scope = _sql_scope(sql, path)
            else:
                # SQLがDB名を書いていれば、そのDBだけを繋ぐ。書いていなければ
                # （DBが1つの環境では素の表名で書くのが自然）全DBを繋いで試す。
                # 繋ぐDBが1つも決まらないと必ず「対象のDBがありません」で落ちるため。
                scope = db.widen_scope(sql, []) or [
                    {"path": str(p), "alias": db.alias_for(p), "name": p.name, "tables": None}
                    for p in db.list_db_files()[:db.MAX_ATTACHED]]
            columns, rows, _ = db.run_select(sql, scope, max_rows=8, params=params)
        except Exception as e:
            last_err = str(e).splitlines()[0][:200]
            tried.append(last_err)
            continue
        return jsonify({"ok": True, "tool": draft, "columns": columns,
                        "rows": [[jsonable(v) for v in r] for r in rows],
                        "home_db": _home_db(sql, path),
                        "attempts": attempt + 1, "tried": tried})

    # 2回とも通らなかった。下書きがあれば返す（人が直せるように）
    return jsonify({"ok": False, "tool": draft, "error": last_err, "tried": tried})


@bp_catalog.post("/api/catalog/glossary/draft")
@admin_required
def draft_glossary():
    body = _body()
    path = db.path_for(body.get("db"))
    rows = _rows(body, "terms")
    if rows is None:
        return jsonify({"error": "用語の形式が正しくありません。"}), 400
    terms = [{"term": r["term"], "description": r.get("description", "")}
             for r in rows if r.get("term") and r.get("description")]
    try:
        result = llm.draft_glossary_sql(path, body.get("table"), terms)
    except Exception as e:
        return jsonify({"error": f"下書きに失敗しました: {e}"}), 500
    # drafted は従来どおり {用語: SQL式}。解説と理由は別に返す
    return jsonify({
        "ok": True,
        "drafted": {k: v["sql"] for k, v in result.items() if v.get("ok")},
        "explanations": {k: v.get("explanation", "") for k, v in result.items() if v.get("ok")},
        "reasons": {k: v["reason"] for k, v in result.items() if not v.get("ok")},
    })


@bp_catalog.post("/api/catalog/draft-table")
@admin_required
def draft_table():
    body = _body()
    path = db.path_for(body.get("db"))
    table = str(body.get("table") or "").strip()
    if not table:
        # 「入力が足りない」を AI の失敗（500）に混ぜない
        return jsonify({"error": "テーブルが指定されていません。"}), 400
    try:
        draft = llm.draft_table_meta(path, table)
    except Exception as e:
        return jsonify({"error": f"AI下書きに失敗しました: {e}"}), 500
    return jsonify({"ok": True, "draft": draft})


@bp_catalog.post("/api/catalog/checks")
@admin_required
def save_checks():
    """検算ルールの保存。空になったらキーごと消す。"""
    body = _body()
    path = db.path_for(body.get("db"))
    # 同じ名前は許す。DB統一後は「同じ検算を拠点ごとに持つ」のが普通で、
    # 名前で弾くと画面から一切保存できなくなる（中身は SQL で区別する）。
    # ただし名前もSQLも完全に同じものは、同じ計算を何度もするだけなので1件にする。
    if _rows(body, "checks") is None:
        return jsonify({"error": "検算の形式が正しくありません。"}), 400
    incoming = verify.normalize(body.get("checks"))
    checks, seen = [], set()
    for ck in incoming:
        key = verify._check_key(ck)
        if key in seen:
            continue
        seen.add(key)
        checks.append(ck)
    dropped = len(incoming) - len(checks)
    meta = catalog.load_meta_for_edit(path)
    conflict = _stale(body, meta, "checks", "検算ルール")
    if conflict:
        return conflict
    if checks:
        meta["checks"] = checks
    else:
        meta.pop("checks", None)
    catalog.save_meta(path, meta)
    verify.clear_cache()          # ルールが変わったので、古い検算結果は捨てる
    return jsonify({"ok": True, "checks": checks,
                    "stamp": catalog.section_stamp(meta, "checks"),
                    **({"dropped": dropped} if dropped else {})})


@bp_catalog.post("/api/catalog/checks/verify")
@admin_required
def verify_checks():
    """検算ルールをその場で実行して、左右の値と差を返す（保存前の内容でよい）。"""
    body = _body()
    path = db.path_for(body.get("db"))
    out = []
    rows = _rows(body, "checks")
    if rows is None:
        return jsonify({"error": "検算の形式が正しくありません。"}), 400
    for raw in rows:
        lsql = str((raw.get("left") or {}).get("sql") or "").strip()
        rsql = str((raw.get("right") or {}).get("sql") or "").strip()
        if not lsql or not rsql:
            out.append({"ok_run": False, "error": "左右の両方にSQLが必要です。"})
            continue
        check = verify.normalize([raw])
        if not check:
            out.append({"ok_run": False, "error": "ルールの形が正しくありません。"})
            continue
        # 検算のSQLは別DBを参照できる。名前を挙げているDBも繋いで実行する
        combined = " ".join([lsql, rsql, str(raw.get("drilldown") or "")])
        scope = _sql_scope(combined, path)
        res = verify.run_check(check[0], scope, use_cache=False)
        out.append({k: res[k] for k in
                    ("ok_run", "match", "left", "right", "diff", "pct", "error", "drill")})
    return jsonify({"results": out})


@bp_catalog.get("/api/catalog/usage")
@admin_required
def er_usage():
    """過去の分析で実際に使われた結合の回数（ER図に重ねる）。"""
    path = db.path_for(request.args.get("db") or "")
    return jsonify(sqlusage.usage_for(db.alias_for(path)))


def _log_glossary_diff(db_file: str, table, before: dict, after: dict) -> None:
    """用語集の一括保存を、用語ごとの差分にして履歴へ。"""
    user = getattr(g.user, "username", None)
    for term in after:
        if term not in before:
            catalog_history.add_catalog_change("glossary", "add", db_file, term, user=user,
                                table=table, after=catalog.strip_lock(after[term]), source="catalog")
            if catalog.is_locked(after[term]):
                catalog_history.add_catalog_change("glossary", "lock", db_file, term, user=user,
                                    table=table, after=catalog.strip_lock(after[term]), source="catalog")
            continue
        if catalog.strip_lock(before[term]) != catalog.strip_lock(after[term]):
            catalog_history.add_catalog_change("glossary", "update", db_file, term, user=user,
                                table=table, before=catalog.strip_lock(before[term]),
                                after=catalog.strip_lock(after[term]), source="catalog")
        # ロックの付け外しも残す（誰がいつ確定した・解除したかが後から分かる）
        if catalog.is_locked(before[term]) != catalog.is_locked(after[term]):
            catalog_history.add_catalog_change(
                "glossary", "lock" if catalog.is_locked(after[term]) else "unlock", db_file, term,
                user=user, table=table, after=catalog.strip_lock(after[term]), source="catalog")
    for term in before:
        if term not in after:
            catalog_history.add_catalog_change("glossary", "remove", db_file, term, user=user,
                                table=table, before=catalog.strip_lock(before[term]), source="catalog")


@bp_catalog.post("/api/catalog/examples")
@admin_required
def save_examples():
    body = _body()
    path = db.path_for(body.get("db"))
    meta = catalog.load_meta_for_edit(path)
    conflict = _stale(body, meta, "examples", "例文")
    if conflict:
        return conflict
    rows = _rows(body, "examples")
    if rows is None:
        return jsonify({"error": "例文の形式が正しくありません。"}), 400
    incoming = [e for e in rows
                if str(e.get("q", "")).strip() and str(e.get("sql", "")).strip()]
    deduped = catalog.dedupe_examples(incoming)
    # 上限は「黙って捨てる」のではなく、何件入らなかったかを応答で知らせる
    over = max(0, len(deduped) - catalog.EXAMPLES_MAX)
    new = deduped[:catalog.EXAMPLES_MAX]

    # 差分は「質問文＋SQL（空白・大文字小文字を無視）」の組で取る。同じSQLで質問文が違う例文は正当に
    # 共存する（重複整理の鍵も同じ）ので、SQL だけで束ねるとロックが片方しか見えない。
    # 質問文や説明だけ変わった例文は、同じSQLの残りと組にして「変更」として履歴に残す
    user = getattr(g.user, "username", None)
    sql_of = lambda e: catalog._norm_sql(str(e.get("sql") or ""))
    key_of = lambda e: (str(e.get("q") or "").strip(), sql_of(e))
    old_items = list(meta.get("examples") or [])
    old_by_key = {key_of(e): e for e in old_items}

    def before_of(e):
        """付け外しで誰が・いつを引き継ぐ元。同じ質問文＋SQL があればそれ、無ければ同じSQLが1件だけならそれ。"""
        hit = old_by_key.get(key_of(e))
        if hit is not None:
            return hit
        same = [o for o in old_items if sql_of(o) == sql_of(e)]
        return same[0] if len(same) == 1 else None

    # ロックの印は画面の鍵マークの状態で付け外し（前から掛かっていれば誰が・いつは引き継ぐ）
    new = [catalog.with_lock(e, bool(e.get("locked")), before_of(e), user or "") for e in new]
    new_by_key = {key_of(e): e for e in new}
    came = [e for e in new if key_of(e) not in old_by_key]        # 増えた組（質問文を直した分も含む）
    # ロック中の例文を変える・消す保存は断る（SQL を変えると別の例文になるので「消した」扱い）
    for old_ in old_items:
        if not catalog.is_locked(old_):
            continue
        new_ = new_by_key.get(key_of(old_))
        if new_ is None:
            mate = next((e for e in came if sql_of(e) == sql_of(old_)), None)
            if mate is None:
                return jsonify({"error": f"例文「{old_.get('q', '')}」はロック中なので削除できません"
                                         "（SQL を変えるのも削除の扱いです）。先にロックを解除してください。",
                                "locked": True}), 409
            if catalog.is_locked(mate):
                return jsonify({"error": f"例文「{old_.get('q', '')}」はロック中なので変更できません。"
                                         "先にロックを解除してください。", "locked": True}), 409
            continue                                   # 解除して質問文を直した（同じ保存で可）
        if catalog.is_locked(new_) and catalog.strip_lock(new_) != catalog.strip_lock(old_):
            return jsonify({"error": f"例文「{old_.get('q', '')}」はロック中なので変更できません。"
                                     "先にロックを解除してください。", "locked": True}), 409
    # 本体を先に書く（履歴を先に残すと、保存に失敗したとき「変えた」記録だけが履歴に出る。点検 2026-11-03）
    meta["examples"] = new
    catalog.save_meta(path, meta)
    # 履歴: 無くなった組と増えた組のうち、同じSQLどうしは「変更」。残りは削除・新規
    gone = [e for e in old_items if key_of(e) not in new_by_key]
    for old_ in gone:
        mate = next((e for e in came if sql_of(e) == sql_of(old_)), None)
        if mate is not None:
            came.remove(mate)
            catalog_history.add_catalog_change("example", "update", path.name, mate.get("q", ""),
                                user=user, before=catalog.strip_lock(old_),
                                after=catalog.strip_lock(mate), source="catalog")
            if catalog.is_locked(old_) != catalog.is_locked(mate):
                catalog_history.add_catalog_change(
                    "example", "lock" if catalog.is_locked(mate) else "unlock", path.name, mate.get("q", ""),
                    user=user, after=catalog.strip_lock(mate), source="catalog")
            continue
        catalog_history.add_catalog_change("example", "remove", path.name, old_.get("q", ""),
                            user=user, before=catalog.strip_lock(old_), source="catalog")
    for e_ in came:
        catalog_history.add_catalog_change("example", "add", path.name, e_.get("q", ""),
                            user=user, after=catalog.strip_lock(e_), source="catalog")
        if catalog.is_locked(e_):
            catalog_history.add_catalog_change("example", "lock", path.name, e_.get("q", ""),
                                user=user, after=catalog.strip_lock(e_), source="catalog")
    for e_ in new:
        old_ = old_by_key.get(key_of(e_))
        if old_ is None:
            continue
        if catalog.strip_lock(old_) != catalog.strip_lock(e_):          # 説明だけ変わった
            catalog_history.add_catalog_change("example", "update", path.name, e_.get("q", ""),
                                user=user, before=catalog.strip_lock(old_),
                                after=catalog.strip_lock(e_), source="catalog")
        if catalog.is_locked(old_) != catalog.is_locked(e_):
            catalog_history.add_catalog_change(
                "example", "lock" if catalog.is_locked(e_) else "unlock", path.name, e_.get("q", ""),
                user=user, after=catalog.strip_lock(e_), source="catalog")

    dropped = len(incoming) - len(deduped)          # 純粋な重複だけを数える
    # 続けて保存できるよう、新しい印を返す（画面は次の保存でこれを送る）
    return jsonify({"ok": True, "dropped": dropped,
                    "stamp": catalog.section_stamp(meta, "examples"),
                    **({"warning": f"例文が上限{catalog.EXAMPLES_MAX}件を超えたため、"
                                   f"超過分 {over} 件は保存されませんでした。"}
                       if over else {}),
                    "examples": meta["examples"]})


@bp_catalog.post("/api/catalog/group")
@admin_required
def save_group():
    """まとまり（表名の接頭辞）のメモを保存する。

    「データ全体の説明」欄は無い。複数の表にまたがる前提はここに書き、
    そのまとまりの表を選んでいるときだけAIに渡る（選択・削除に追随する）。
    """
    body = _body()
    path = db.path_for(body.get("db"))
    gkey = str(body.get("group") or "").strip()
    prof = catalog.profile_db(path)
    desc = (body.get("description") or "").strip()
    alive = any(t.startswith(gkey + "__") for t in prof["tables"])
    # 表が無いまとまりへの「書き込み」は拒む。ただし「消す」（空文字）は通す。
    # 表を全部消したあとメモだけ残ると、乖離警告が出るのに直す手段が無くなる。
    if not gkey or (not alive and desc):
        return jsonify({"error": "そのまとまりの表がありません。"}), 400
    meta = catalog.load_meta_for_edit(path)
    groups = meta.setdefault("groups", {})
    if desc:
        groups[gkey] = {"description": desc}
    else:
        groups.pop(gkey, None)
    if not groups:
        meta.pop("groups", None)
    catalog.save_meta(path, meta)
    return jsonify({"ok": True})


@bp_catalog.post("/api/catalog/group/check")
@admin_required
def check_group():
    """まとまりのメモを点検する。書き換えはしない（指摘を返すだけ）。

    機械で分かるぶん（存在しない表・まとまりへの参照）はカタログ画面の上に
    自動で出ているので、ここではAIの目に頼るぶんだけを返す。
    """
    if not llm.is_configured():
        return jsonify({"error": "AIが未設定です。「モデル設定」画面で接続先とAPIキーを設定してください。"}), 400
    body = _body()
    path = db.path_for(body.get("db"))
    group = str(body.get("group") or "").strip()
    try:
        findings = llm.review_group_memo(path, group, str(body.get("description") or ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"点検に失敗しました: {e}"}), 500
    return jsonify({"ok": True, "findings": findings})


@bp_catalog.post("/api/catalog/tool")
@admin_required
def save_tool():
    """ユーザー定義ツールの追加・更新・削除。"""
    body = _body()
    path = db.path_for(body.get("db"))
    meta = catalog.load_meta_for_edit(path)
    items = list(meta.get("tools") or [])
    name = body.get("name")

    gone = None            # 無くなる道具の名前（マイロボットへの影響を知らせる用）
    if body.get("action") == "delete":
        items = [t for t in items if t.get("name") != name]
        gone = name
    else:
        tool = body.get("tool") or {}
        # 既存の名前も見て検証する。見ていないと、新規作成で同名を付けたとき
        # 既存のツールを黙って上書きしてしまう（更新は original の名前だけ除く）。
        original = body.get("original") or ""
        others = {t.get("name") for t in items if t.get("name") != original}
        errors = custom_tools.validate_custom_tool(tool, others)
        if errors:
            return jsonify({"error": " / ".join(errors)}), 400
        items = [t for t in items if t.get("name") != (original or name)]
        items.append(tool)
        if original and original != tool.get("name"):
            gone = original            # 改名。旧名の手順は次の実行で止まる
    if items:
        meta["tools"] = items
    else:
        meta.pop("tools", None)
    catalog.save_meta(path, meta)
    # 表の削除と同じ考え方で、動かなくなるマイロボットを知らせる（勝手に直さない）
    robots = _robots_using_tool(gone) if gone else []
    # いまのツールの一覧も返す。画面は保存のあと読み直すが、他の書きかけがあると
    # 読み直しを断れる。断ったときも、画面の控え（CAT.custom）が古いままにならないように
    return jsonify({"ok": True, "robots": robots,
                    "tools": custom_tools.collect_everywhere(include_disabled=True)})


@bp_catalog.post("/api/catalog/builtin")
@admin_required
def save_builtin():
    body = _body()
    path = db.path_for(body.get("db"))
    name = str(body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "ツールが指定されていません。"}), 400
    meta = catalog.load_meta_for_edit(path)
    over = dict(meta.get("builtin_tools") or {})
    over[name] = {"enabled": bool(body.get("enabled", True)),
                  "description": (body.get("description") or "").strip()}
    if not over[name]["description"] and over[name]["enabled"]:
        over.pop(name)
    meta["builtin_tools"] = over
    catalog.save_meta(path, meta)
    return jsonify({"ok": True})


# ==========================================================================
# ===== 元 web/import_bp.py
# データ取り込み画面。Excel / CSV / TXT から DB・テーブルを作り、定期更新も設定する。
# ==========================================================================
from datetime import datetime
from pathlib import Path

from flask import Blueprint, g, jsonify, render_template, request

import catalog
import cleanup
import config
import db
import history
import importer
import jobs
import scheduler


bp_import = Blueprint("imp", __name__)


@bp_import.get("/import", endpoint="index")
@admin_required
def import_index():
    return render_template(
        "import.html",
        dirs=importer.dir_status(),
        extensions=", ".join(config.IMPORT_EXTENSIONS),
        delimiters=list(importer.DELIMITERS),
        db_files=[f.name for f in db.list_db_files()],
        existing={f.name: importer.existing_tables(f) for f in db.list_db_files()},
        groups=_group_choices(),
        manage=_manage_view(),
        intervals=list(jobs.INTERVALS),
        modes=jobs.MODES,
        default_ts=config.IMPORT_TIMESTAMP_COLUMN,
        max_keep=jobs.MAX_KEEP_RUNS,
        dirs_editable=config.IMPORT_DIRS_EDITABLE,
        allow_upload=config.IMPORT_ALLOW_UPLOAD,
        scraper_dir=str(config.SCRAPER_DIR),
        scrape_timeout=importer.scrape_defaults()[0],
        scrape_interval=importer.scrape_defaults()[1],
        scrape_limits={"timeout_min": importer.SCRAPER_TIMEOUT_MIN_SEC,
                       "timeout_max": importer.SCRAPER_TIMEOUT_MAX_SEC,
                       "interval_max": importer.SCRAPER_INTERVAL_MAX_MIN},
    )


def _group_choices() -> list[dict]:
    """取り込み先で選べる「まとまり」。いま表があるものだけを出す。

    まとまりは表名の接頭辞（まとまり__表名）で決まる。この規約を利用者に
    手入力させると、綴りを1文字違えただけで新しいまとまりができてしまう。
    """
    out = []
    for f in db.list_db_files():
        prof = catalog.profile_db(f)
        keys = sorted({t.split("__", 1)[0] for t in prof["tables"] if "__" in t})
        out.extend({"key": k} for k in keys)
    return out


def _manage_view() -> dict:
    """「DBの管理」タブが必要とするもの一式。

    定期取り込みは対象テーブルに紐づけて見せるので、DB→テーブル→そのテーブルを
    更新するジョブ、という並びにまとめる。テーブルが消えた・まだ作られていない
    ジョブは宙に浮くので orphans に分けて、画面から必ず触れるようにする。
    """
    by_target: dict[tuple, list[dict]] = {}
    for j in jobs.list_jobs():
        by_target.setdefault((j.get("db_file"), j.get("table")), []).append(j)

    used: set[tuple] = set()
    dbs = []
    for f in db.list_db_files():
        try:
            names = importer.existing_tables(f)
        except Exception as e:
            dbs.append({"name": f.name, "error": str(e), "tables": []})
            continue
        tables = []
        for t in names:
            js = by_target.get((f.name, t), [])
            if js:
                used.add((f.name, t))
            info = importer.table_info(f, t, js[0].get("timestamp_column") if js else None)
            tables.append({**info, "jobs": [_job_row(j) for j in js]})
        st = f.stat()
        try:
            n_views = len(importer.list_views(f))      # ビューは tables に入れない（実体が無い）。数だけ別に出す
        except (sqlite3.Error, OSError):
            n_views = 0
        dbs.append({"name": f.name, "size": st.st_size,
                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                    "tables": tables, "n_views": n_views})

    orphans = [_job_row(j) for key, js in by_target.items() if key not in used for j in js]
    return {"dbs": dbs, "orphans": orphans, "locked": _locked_tables(),
            "sched": scheduler.scheduler_status()}


def _locked_tables() -> dict:
    """手で更新してはいけないテーブル。{DBファイル: {テーブル: 理由}}

    定期実行＋追記のテーブルは、画面からの1回きりの取り込みでも
    余計な取得日時が1回ぶん増えて更新間隔が崩れるので、そちらも止める。
    """
    out: dict[str, dict] = {}
    for j in jobs.list_jobs():
        why = jobs.manual_run_blocked(j)
        if not why and j.get("realtime") and j.get("enabled") is not False:
            # リアルタイム更新の表は、元ファイルの変化を見て自動で入れ替わる。
            # 手で別のファイルを入れても、次の質問のときに元のファイルの内容へ
            # 戻ってしまう（入れたつもりのデータが黙って消える）
            why = (f"「{j.get('name') or 'この設定'}」はリアルタイム更新（元ファイルの"
                   "変化を見て自動で入れ替え）に設定されています。手で入れ替えても、"
                   "次に質問したときに元ファイルの内容へ戻ります。"
                   "入れ替えたいときは、この設定のリアルタイム更新を止めてから"
                   "実行してください。")
        if why:
            out.setdefault(j.get("db_file", ""), {})[j.get("table", "")] = why
    return out


def _job_row(j: dict) -> dict:
    nxt = jobs.next_run_at(j)
    kept = None
    if j.get("timestamp_column"):
        try:
            kept = importer.run_count(config.DATA_DIR / j["db_file"], j["table"],
                                      j["timestamp_column"])
        except Exception:
            kept = None
    # 画面はこれらのキーを必ず読むので、古い定義や手書きのジョブでも欠けないよう埋める
    defaults = {"sheet": None, "delimiter": None, "header_row": 0, "start_at": "",
                "realtime": False,
                "timestamp_column": None, "keep_runs": None, "enabled": True,
                "last_run": "", "last_status": "", "last_message": "", "columns": [],
                "last_degraded": [],
                "source_kind": "file", "scrape_file": "",
                "scrape_timeout_sec": importer.scrape_defaults()[0],
                "scrape_interval_minutes": importer.scrape_defaults()[1]}
    return {**defaults, **j,
            "interval_label": jobs.interval_label(j.get("interval_minutes", 0)),
            "mode_label": "追記" if j.get("mode") == "append" else "全件入れ替え",
            "source_label": (jobs.source_label(j) if jobs.is_scraper(j)
                             else importer.display_name(Path(j.get("source", "")))),
            "kept": kept,
            "manual_blocked": jobs.manual_run_blocked(j),
            "next_label": nxt.strftime("%m-%d %H:%M") if nxt else "手動のみ"}


# =============================================================================
# 取り込み元フォルダの管理とファイル選択
# =============================================================================

@bp_import.get("/api/import/dirs")
@admin_required
def dirs_list():
    return jsonify({"dirs": [{k: (str(v) if k == "path" else v) for k, v in d.items()}
                             for d in importer.dir_status()],
                    "editable": config.IMPORT_DIRS_EDITABLE and bool(g.user.is_admin)})


@bp_import.post("/api/import/dirs")
@admin_required
def dirs_edit():
    """取り込み元フォルダの追加・削除。読める範囲が広がる操作なので管理者だけ。"""
    if not g.user.is_admin:
        return jsonify({"error": "取り込み元フォルダの変更は管理者のみです。"}), 403
    body = _body()
    try:
        if body.get("action") == "remove":
            # 外せなかった（env で決めたフォルダ・一覧に無いフォルダ）ときに
            # 「外しました」と答えない。画面は ok を見て消えたものとして描く
            if not importer.remove_dir(body.get("path", "")):
                return jsonify({"error": "このフォルダは外せませんでした"
                                         "（env で決めたフォルダ、または一覧にありません）。",
                                "dirs": importer.dir_status()}), 400
        else:
            importer.add_dir(body.get("path", ""))
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "dirs": importer.dir_status()})


@bp_import.post("/api/import/browse", endpoint="browse")
@admin_required
def _w_browse():
    """フォルダを1階層ぶん開く（エクスプローラ風の選択画面用）。"""
    try:
        return jsonify(importer.browse(_body().get("path") or None))
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400


# =============================================================================
# プレビューと取り込み
# =============================================================================

def _read_source(body: dict, nrows=None):
    """サーバのフォルダ / アップロード のどちらからでも DataFrame を返す。"""
    delim = importer.DELIMITERS.get(body.get("delimiter") or "自動判定")
    header = int(body.get("header_row") or 0)
    sheet = body.get("sheet") or None
    token = body.get("upload")
    if token:
        item = _fs_get(token, g.user.username)
        if item is None:
            raise importer.ImportError_(
                "アップロードしたファイルが見つかりません。もう一度選び直してください。")
        return importer.read_upload(item["data"], item["filename"], sheet=sheet,
                                    header_row=header, delimiter=delim, nrows=nrows,
                                    trusted=bool(item.get("trusted")))
    return importer.read_table(Path(body.get("path", "")), sheet=sheet, header_row=header,
                               delimiter=delim, nrows=nrows)


def _import_columns(body: dict):
    """本文の列の一覧（取り込む列だけ）を取り込みで使う形にして、(列の一覧, 型の不備の文) を返す。

    型は決まった3種類だけを通し、決まった綴りにそろえる（理由は importer.check_column_types）。
    不備が無ければ文は ""。type の項目が無い列も、英語の 500 にせず同じ文で断る。
    """
    cols = [{"元の列名": c["source"], "列名": importer.safe_name(c["name"], c["source"]),
             "型": c.get("type")} for c in (body.get("columns") or []) if c.get("include")]
    try:
        importer.check_column_types(cols)
    except importer.ImportError_ as e:
        return cols, str(e)
    return cols, ""


# =============================================================================
# Webスクレイピング（scrapers/ の .py を試して、出来たファイルを取り込み元にする）
# =============================================================================

@bp_import.get("/api/scrapers")
@admin_required
def scrapers_list():
    d = importer.scraper_dir()
    timeout, interval = importer.scrape_defaults()
    return jsonify({"dir": str(d), "ok": d.is_dir(), "scrapers": importer.list_scrapers(),
                    "timeout_sec": timeout, "interval_minutes": interval})


@bp_import.post("/api/scrapers/test")
@admin_required
def scrapers_test():
    """スクリプトを1回実行して、出来たファイルの名前とシート名を返す。

    出来たファイルはアップロードと同じ預かり場所（メモリ）に置き、
    プレビューと登録直後の初回取り込みはそこから読む。ディスクには残さない。
    """
    body = _body()
    try:
        timeout = int(body.get("timeout_sec") or config.SCRAPER_TIMEOUT_SEC)
    except (TypeError, ValueError):
        return jsonify({"error": "タイムアウト（秒）は数値で指定してください。"}), 400
    if not (importer.SCRAPER_TIMEOUT_MIN_SEC <= timeout <= importer.SCRAPER_TIMEOUT_MAX_SEC):
        return jsonify({"error": f"タイムアウト（秒）は {importer.SCRAPER_TIMEOUT_MIN_SEC}〜"
                                 f"{importer.SCRAPER_TIMEOUT_MAX_SEC} の範囲で指定してください。"}), 400
    try:
        out = importer.run_scraper(body.get("name", ""), timeout)
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"実行に失敗しました: {e}"}), 500
    files = [{"name": f["name"], "size": len(f["data"]), "sheets": f["sheets"],
              "upload": _fs_put(f["data"], f["name"], "application/octet-stream",
                                g.user.username, trusted=True,
                                label=f"スクレイピング: {body.get('name')} → {f['name']}")}
             for f in out["files"]]
    print(f"[scraper] {body.get('name')} を試行: {len(files)}ファイル / "
          f"{out['seconds']}秒（{g.user.username}）")
    return jsonify({"ok": True, "files": files, "seconds": out["seconds"],
                    "log": out["log"]})


# =============================================================================
# 出力先フォルダ（作ったファイルをサーバ上の決まった場所にも置く）
# =============================================================================

@bp_import.get("/output", endpoint="output")
@admin_required
def output_index():
    """データカタログの「出力」タブ。出力先フォルダの設定。"""
    return render_template("output.html", output=importer.output_dir_status())


@bp_import.get("/api/output-dir")
@admin_required
def output_dir_get():
    return jsonify(importer.output_dir_status())


@bp_import.post("/api/output-dir")
@admin_required
def output_dir_set():
    """出力先フォルダを保存する（空で「使わない」）。書けるかまで確かめてから保存。"""
    try:
        st = importer.save_output_dir(_body().get("path") or "", user=g.user.username)
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    print(f"[output] 出力先フォルダ: {st['path'] or '（なし）'}（{g.user.username}）")
    return jsonify({"ok": True, **st})


@bp_import.post("/api/import/upload")
@admin_required
def upload():
    """手元のPCから選んだファイルを受け取る。ディスクには書かず、メモリに預かる。"""
    f = request.files.get("file")
    if f is None:
        return jsonify({"error": "ファイルが選ばれていません。"}), 400
    data = f.read()
    try:
        importer.check_upload(data, f.filename or "")
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    token = _fs_put(data, f.filename or "upload", "application/octet-stream",
                          g.user.username)
    try:
        sheets = importer.upload_sheet_names(data, f.filename or "")
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "upload": token, "name": f.filename,
                    "size": len(data), "sheets": sheets})


@bp_import.post("/api/import/preview", endpoint="preview")
@admin_required
def _w_preview():
    body = _body()
    token = body.get("upload")
    try:
        if token:
            item = _fs_get(token, g.user.username)
            if item is None:
                raise importer.ImportError_(
                    "アップロードしたファイルが見つかりません。もう一度選び直してください。")
            stem = Path(item["filename"]).stem
            sheets = importer.upload_sheet_names(item["data"], item["filename"],
                                                 trusted=bool(item.get("trusted")))
        else:
            path = Path(body.get("path", ""))
            stem = path.stem
            sheets = importer.sheet_names(path)
        df = _read_source(body, nrows=2000)
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"読み込みに失敗しました: {e}"}), 400

    plan = importer.plan_columns(df)
    head = df.head(config.IMPORT_PREVIEW_ROWS)
    return jsonify({
        "ok": True, "sheets": sheets,
        "columns": [str(c) for c in df.columns],
        "rows": jsonable(head.values.tolist()),
        "scanned": len(df),
        "plan": [{**p, "include": True} for p in plan],
        "suggest_table": importer.safe_name(stem, table=True),
        "suggest_db": stem,
    })


def _log_manual(db_path, body: dict, mode: str, ok: bool, message: str,
                started, **kw) -> None:
    """画面からの1回きりの取り込みを履歴に残す（成功も失敗も）。"""
    upload = body.get("upload")
    item = _fs_get(upload, g.user.username) if upload else None
    source = (((item or {}).get("label") or "（自分のPCからアップロード）") if upload
              else body.get("path", ""))
    history.add_import_record(db_path.name if db_path else (body.get("db_file") or ""),
                importer.safe_name(body.get("table", ""), table=True), ok, message,
                kind="manual", mode=mode, source=source,
                sheet=body.get("sheet") or None,
                user=getattr(g.user, "username", None), started=started, **kw)


@bp_import.post("/api/import/run")
@admin_required
def run():
    body = _body()
    cols, type_error = _import_columns(body)
    if not cols:
        return jsonify({"error": "取り込む列が選ばれていません。"}), 400
    if type_error:
        return jsonify({"error": type_error}), 400
    # 表は必ずどれかのまとまりに入れる（まとまり__表名）。画面でも選ばせているが、
    # ここを通さないと、まとまりに属さない表がカタログに紛れ込む。
    # 代わりの名前は使わせない（空のまま "col" になると、足りないのが
    # まとまりなのか表名なのか分からない案内になる）
    tname = importer.safe_name(body.get("table", ""), "", table=True)
    if not tname:
        return jsonify({"error": "テーブル名を入力してください。"}), 400
    if "__" not in tname.strip("_"):
        return jsonify({"error": "まとまりを選んでください"
                                 "（テーブルは「まとまり__テーブル名」の形で作ります）。"}), 400

    mode = body.get("mode") or "replace"
    ts_col = (body.get("timestamp_column") or "").strip() or None
    keep = body.get("keep_runs")
    # 追記は「決めた間隔で1回ぶんずつ溜める」ための設定なので、手で1回だけ取り込む
    # 道は用意しない。押せてしまうと1回ぶん余計に増え、保存回数の数え方が崩れる。
    # （画面でもボタンを無効にしているが、APIを直接叩かれても同じ扱いにする）
    if mode == "append":
        return jsonify({"error":
                        "追記では「いま取り込む」は使えません。"
                        "更新間隔を決めて定期取り込みに登録してください"
                        "（手で取り込むと1回ぶん余計に増えて、"
                        "保存回数の数え方が崩れるため）。"}), 400
    # 1回きりの取り込みでも、定期取り込みと同じ条件を課す。
    # 後から定期化したときに「取得日時が無い古い行」が残らないようにするため。
    # 間隔は「1回きり」の話なので、ここでは判定に含めない。
    errors = jobs.validate_job({"db_file": "x", "table": "x", "source": "x", "mode": mode,
                            "timestamp_column": ts_col, "keep_runs": keep,
                            "interval_minutes": 1})
    if errors:
        return jsonify({"error": " / ".join(errors)}), 400
    if mode == "append":
        keep = int(keep)

    # 取り込み先は常に唯一のDB。クライアントが何を送ってきても選ばせない
    # （このアプリはDBを1つだけ持つ設計。空DBは起動時に自動で用意される）。
    sole = db.list_db_files()
    if not sole:
        return jsonify({"error": "データの保存先が見つかりません。アプリを再起動してください。"}), 500

    # 定期実行＋追記のテーブルは、手で足すと取得日時が1回ぶん余計に増えて
    # 更新間隔が崩れる。定期取り込みの「▶ 今すぐ更新」と同じ理由で止める。
    target_db = sole[0].name
    locked = _locked_tables().get(target_db, {}).get(
        importer.safe_name(body.get("table", ""), table=True))
    if locked:
        return jsonify({"error": locked}), 400

    # 画面が「新しい表を作る」つもりだったのか「作り直す」つもりだったのかを確かめる。
    # 画面を開いたあとに、別の管理者が同じ名前の表を作った・別の表をこの名前に改名した
    # 場合、作り直しはその人のデータを黙って捨ててしまう（元に戻せない）
    existed = tname in importer.existing_tables(sole[0]) if sole[0].exists() else False
    assumed = body.get("existed")
    if isinstance(assumed, bool) and assumed != existed:
        return jsonify({
            "error": (f"この画面を開いたあとに「{tname}」が作られました。"
                      "そのまま取り込むと、その中身を全部入れ替えてしまいます。"
                      "画面を読み直して、作り直すかどうかを選び直してください。"
                      if existed else
                      f"この画面を開いたあとに「{tname}」が無くなりました（削除・改名）。"
                      "画面を読み直してから取り込んでください。"),
            "stale": True, "existed": existed}), 409

    started = datetime.now()
    db_path = None
    try:
        db_path = sole[0]
        full = _read_source(body)
        n, degraded = importer.import_dataframe(
            db_path, body["table"], full, cols, mode=mode, timestamp_col=ts_col)
        removed = (importer.prune_runs(db_path, body["table"], ts_col, keep)
                   if mode == "append" else 0)
        kept = importer.run_count(db_path, body["table"], ts_col)
    except importer.ImportError_ as e:
        _log_manual(db_path, body, mode, False, str(e), started, keep=keep)
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        _log_manual(db_path, body, mode, False, f"取り込みに失敗しました: {e}",
                    started, keep=keep)
        return jsonify({"error": f"取り込みに失敗しました: {e}"}), 500

    message = f"{n:,}行を{'追記' if mode == 'append' else '全件入れ替え'}しました。"
    if mode == "append":
        message += f" 保持 {kept}/{keep}回"
        if removed:
            message += f"（古い {removed:,}行を削除）"
    _log_manual(db_path, body, mode, True, message, started,
                rows=n, removed=removed, kept=kept, keep=keep)

    # 触った表だけ測り直す（全部だと本番では45秒かかり、5行のファイルでも同じだけ待つ）
    catalog.refresh_profile(db_path, tname)   # tname は実際に書き込んだ表の綴り
    return jsonify({"ok": True, "rows": n, "degraded": degraded, "removed": removed,
                    "kept": kept, "keep": keep if mode == "append" else None,
                    "timestamp_column": importer.safe_name(ts_col, "取得日時"),
                    "db": db_path.name,
                    "table": importer.safe_name(body["table"], table=True)})


@bp_import.get("/api/import/manage")
@admin_required
def manage_view():
    return jsonify(_manage_view())


@bp_import.get("/api/import/table")
@admin_required
def table_detail():
    """テーブルを開いたときに読む中身（サンプル行と更新履歴）。

    一覧を出すたびに全テーブルを走査すると重いので、開いたものだけ取りに来る。
    """
    db_file = request.args.get("db", "")
    table = request.args.get("table", "")
    path = config.DATA_DIR / db_file
    if path.parent.resolve() != config.DATA_DIR.resolve() or not path.exists():
        return jsonify({"error": "DBが見つかりません。"}), 404
    ts = next((j.get("timestamp_column") for j in jobs.list_jobs()
               if j.get("db_file") == db_file and j.get("table") == table), None)
    return jsonify({
        "sample": jsonable(importer.sample_rows(path, table, timestamp_col=ts)),
        "history": history.for_table(db_file, table, limit=50),
        "kinds": history.IMPORT_RECORD_KINDS,
    })


@bp_import.get("/api/import/impact")
@admin_required
def impact():
    """消す前の下見。何が巻き添えになるかを返す（何も書き換えない）。

    どのテーブルを消すかは table で指定する。
    """
    try:
        path = db.path_for(request.args.get("db") or "")
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    table = request.args.get("table") or ""
    if not table:
        return jsonify({"error": "テーブルを指定してください。"}), 400
    found = cleanup.table_impact(path, table)
    return jsonify({"db": path.name, "table": table,
                    "groups": cleanup.summarize(found)})


@bp_import.post("/api/import/drop-table", endpoint="drop_table")
@admin_required
def _w_drop_table():
    """テーブルを消して、カタログに残る参照も一緒に片づける。

    掃除をしないと、存在しないテーブルの説明がAIに渡り続け、
    例文の検証は no such table で落ちる。
    """
    body = _body()
    try:
        path = db.path_for(body.get("db") or "")
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    table = str(body.get("table") or "").strip()
    if not table:
        return jsonify({"error": "テーブル名がありません。"}), 400
    # このテーブル／ビューを使っているビューがあると、消したあとそれが壊れて残り、
    # そのDBの改名が全部できなくなる（SQLiteが無関係な表の ALTER まで断るため）。
    # 黙って消さず、一度確認する
    using = cleanup.views_using(path, table)
    if using and not body.get("force"):
        return jsonify({
            "error": f"'{table}' は次のビューが使っています: {'、'.join(using)}。"
                     "このまま消すと、それらのビューは動かなくなり、"
                     "さらにこのDBでは表の改名が一切できなくなります。"
                     "先にビューを直すか削除してください。",
            "broken_views": using}), 409
    try:
        table = importer.drop_table(path, table)   # 実物の綴りで掃除する
    except ImportError_ as e:
        return jsonify({"error": str(e)}), 404
    # ここまで来たら実物はもう消えている（コミット済み）。このあとの掃除が
    # 落ちても「削除できませんでした」ではない。素の500にすると、利用者は
    # 消えていないと思って何度も押すことになるので、掃除だけの失敗として伝える
    warn = None
    try:
        done = cleanup.clean_table(path, table,
                                   drop_jobs=body.get("drop_jobs", True) is not False)
    except Exception as e:
        print(f"[import] {table} は削除しましたが、後片づけで失敗しました: {e}")
        done, warn = {}, (f"表は削除しました。ただし、カタログなどの後片づけだけができませんでした（{e}）。"
                          "もう一度「削除」を押すか、カタログの説明・用語集に残った"
                          f"「{table}」の記述を手で消してください。")
    print(f"[import] {path.name} の {table} を削除しました（{g.user.username}）")
    # 掃除で用語集・例文・検算が変わる。新しい印を返さないと、開いたままの
    # 画面からの次の保存が「別の場所で変わりました」で拒まれ、
    # 読み直しで書きかけが失われる
    return jsonify({"ok": True, "groups": cleanup.summarize(done),
                    "warning": warn, "stamps": _stamps_of(path)})


# =============================================================================
# 定期取り込み
# =============================================================================

@bp_import.post("/api/jobs/save")
@admin_required
def job_save():
    body = _body()
    # 取り込み元は「サーバのフォルダのファイル」か「スクレイピングのスクリプト」。
    # スクリプトは名前だけ受け取り、scrapers/ 直下にある実物に限る
    scraper = str(body.get("scraper") or "").strip()
    if scraper:
        try:
            importer.scraper_path(scraper)
        except importer.ImportError_ as e:
            return jsonify({"error": str(e)}), 400
    elif body.get("upload") or not body.get("path"):
        return jsonify({"error": "アップロードしたファイルは定期取り込みに登録できません"
                                 "（サーバ上に置かれていないため、次回以降読み直せません）。"
                                 "取り込み元フォルダに置いたファイルを選んでください。"}), 400
    cols, type_error = _import_columns(body)
    # 取り込み先は常に唯一のDB（クライアントの指定は使わない）
    sole = db.list_db_files()
    if not sole:
        return jsonify({"error": "データの保存先が見つかりません。アプリを再起動してください。"}), 500
    db_file = sole[0].name
    draft = {
        "id": body.get("id"),
        "name": (body.get("name") or "").strip() or Path(scraper or body.get("path", "")).stem,
        "source": scraper or body.get("path"), "sheet": body.get("sheet") or None,
        "source_kind": "scraper" if scraper else "file",
        "header_row": int(body.get("header_row") or 0),
        "delimiter": importer.DELIMITERS.get(body.get("delimiter") or "自動判定"),
        # table=True でないと「まとまり__表名」の __ が _ に潰され、
        # 手動取り込みで作った表と定期取り込みの書き込み先が食い違う
        # 代わりの名前は使わせない。空のまま "col" になると、
        # validate_job の「テーブルを指定してください」が効かなくなる
        "db_file": db_file, "table": importer.safe_name(body.get("table", ""), "", table=True),
        "mode": body.get("mode") or "replace",
        "timestamp_column": (body.get("timestamp_column") or "").strip() or None,
        # 取得日時は全件入れ替えでも付ける（いつ時点のデータかを残すため）
        "keep_runs": body.get("keep_runs"),
        "start_at": (body.get("start_at") or "").strip(),
        "columns": cols,
        "interval_minutes": jobs.INTERVALS.get(body.get("interval") or "手動のみ", 0),
        # リアルタイム更新（質問のたびに元ファイルの更新を確認して取り込み直す）
        "realtime": bool(body.get("realtime")),
        "enabled": True,
    }
    # 取り込み方は2通りしかない。画面もこの形で聞くが、APIを直接叩かれても
    # 同じ形に寄せる（中途半端な組み合わせを保存させない）。
    #   全件入れ替え … ファイルの鏡写し。登録時に1回取り込み、以降は質問のたびに追随。
    #                   定期実行は使わない（間隔＝手動のみ・リアルタイム＝ON）
    #   追記         … 時系列で溜める。定期実行が必須で、リアルタイムは使えない
    if draft["mode"] == "append":
        draft["realtime"] = False
    else:
        draft["realtime"] = True
        draft["interval_minutes"] = 0
    if scraper:
        # どの出来上がりファイルを使うか、1回にどれだけ待つか、質問に応じた
        # 取り直しを最短で何分あけるか。空なら既定値（validate_job が範囲を見る）
        draft["scrape_file"] = str(body.get("scrape_file") or "").strip()
        def_timeout, def_interval = importer.scrape_defaults()
        draft["scrape_timeout_sec"] = (body.get("scrape_timeout_sec")
                                       if body.get("scrape_timeout_sec") not in (None, "")
                                       else def_timeout)
        # 最小間隔は「質問に応じた取り直し」＝全件入れ替えのときだけ意味を持つ。
        # 追記では画面の欄も隠れているので、送られてきても既定に戻す
        draft["scrape_interval_minutes"] = (body.get("scrape_interval_minutes")
                                            if draft["mode"] != "append"
                                            and body.get("scrape_interval_minutes") not in (None, "")
                                            else def_interval)
    errors = jobs.validate_job(draft)
    if type_error:
        errors.append(type_error)          # 列の型の不備も、ほかの不備といっしょに知らせる
    if errors:
        return jsonify({"error": " / ".join(errors)}), 400
    if scraper:
        draft["scrape_timeout_sec"] = int(draft["scrape_timeout_sec"])
        draft["scrape_interval_minutes"] = int(draft["scrape_interval_minutes"])
    # 同じ取り込み元→同じテーブルは1つだけ。2つあると同時刻に2回追記されて全行が二重になる
    dup = jobs.find_duplicate(draft)
    if dup:
        return jsonify({"error":
                        f"この取り込み元と保存先の定期取り込み「{dup.get('name')}」はすでに登録されています"
                        f"（{jobs.interval_label(dup.get('interval_minutes') or 0)}）。"
                        "頻度や停止はデータカタログの各テーブルの「管理」で変更できます。"}), 400
    # 別のファイルから同じテーブルへの2本目も止める。許すと、どちらかの
    # ファイルが更新されるたびに表の中身が入れ替わる綱引きになる。
    clash = jobs.find_target_clash(draft)
    if clash:
        src = Path(str(clash.get("source") or "")).name or "別のファイル"
        return jsonify({"error":
                        f"このテーブルには、別の取り込み元「{src}」の設定"
                        f"「{clash.get('name')}」がすでにあります。"
                        "1つのテーブルに複数の取り込みを重ねると、内容がどちらの"
                        "ファイルとも一致しなくなります。既存の設定を削除するか、"
                        "別のテーブル名を指定してください。"}), 400
    if draft["mode"] == "append":
        draft["keep_runs"] = int(draft["keep_runs"])
    saved = jobs.save_job(draft)

    # 全件入れ替えは登録した時点で1回取り込む。以降はリアルタイム更新が
    # 面倒を見るので、これをやらないと「登録したのに中身が空」のまま、
    # 最初の質問が来るまでテーブルができない。
    first = None
    if saved.get("mode") != "append":
        # スクレイピングは、画面で「試す」を押したときの出来上がりがまだ預かり場所に
        # あれば、それを使う（登録のために相手サイトへもう一度取りに行かない）。
        # 無ければ（預かり場所から溢れた等）その場で取りに行く
        fetched = None
        if scraper and body.get("upload"):
            item = _fs_get(body["upload"], g.user.username)
            if item is not None and item.get("trusted"):
                fetched = {"files": [{"name": item["filename"], "data": item["data"],
                                      "sheets": []}]}
        res = jobs.run_job(saved, kind="job", user=getattr(g.user, "username", None),
                           fetched=fetched)
        # 表の一覧の控えは run_job の中で直している（定期・リアルタイムと同じ）
        if not res.get("ok"):
            print(f"[import] 登録直後の取り込みに失敗: {res.get('message')}")
        first = {"ok": res.get("ok"), "rows": res.get("rows"),
                 "message": res.get("message")}
        saved = jobs.get_job(saved.get("id", "")) or saved

    return jsonify({"ok": True, "job": _job_row(saved), "first_run": first})


@bp_import.post("/api/jobs/run")
@admin_required
def job_run():
    body = _body()
    # 画面から押した実行は、裏のスケジューラと区別できるように印を付けて履歴に残す
    who = getattr(g.user, "username", None)
    job = jobs.get_job(body.get("id", ""))
    if job is None:
        return jsonify({"error": "ジョブが見つかりません。"}), 404
    blocked = jobs.manual_run_blocked(job)
    if blocked:
        return jsonify({"error": blocked}), 400
    results = [(job, jobs.run_job(job, kind="job", user=who))]
    # 表の一覧の控えは run_job の中で直している（定期・リアルタイムと同じ）
    return jsonify({"ok": True,
                    "results": [{"name": j.get("name"), **r} for j, r in results],
                    "jobs": [_job_row(x) for x in jobs.list_jobs()]})


@bp_import.post("/api/jobs/update")
@admin_required
def job_update():
    body = _body()
    # 読んで直して保存するまでを予定の鍵の中で行う。鍵の外でやると、ちょうど
    # 動いた定期実行の記録（取り込んだ版・最後に動いた時刻）を巻き戻してしまう
    with jobs._jobs_lock:
        job = jobs.get_job(body.get("id", ""))
        if job is None:
            return jsonify({"error": "ジョブが見つかりません。"}), 404
        if "enabled" in body:
            job["enabled"] = bool(body["enabled"])
        if body.get("interval"):
            # 知らない言い方は黙って「手動のみ（0分）」にしない。落ちると、設定した
            # つもりの定期取り込みが二度と動かず、しかも画面では設定済みに見える
            if body["interval"] not in jobs.INTERVALS:
                return jsonify({"error": f"更新の頻度「{body['interval']}」は選べません"
                                         f"（選べるのは {'、'.join(jobs.INTERVALS)}）。"
                                         "画面を読み直してから選んでください。"}), 400
            job["interval_minutes"] = jobs.INTERVALS[body["interval"]]
        if "realtime" in body:
            job["realtime"] = bool(body["realtime"])
        # スクレイピングの「1回にどれだけ待つか」「質問に応じた取り直しの最小間隔」は
        # 登録した設定ごとに変えられる（範囲は validate_job が見る）
        scrape_keys = [k for k in ("scrape_timeout_sec", "scrape_interval_minutes")
                       if k in body and jobs.is_scraper(job)]
        for k in scrape_keys:
            job[k] = body[k]
        # 開始日時は触らないので過去チェックはしない（登録時に済んでいる）
        errors = jobs.validate_job(job, check_start=False)
        if errors:
            return jsonify({"error": " / ".join(errors)}), 400
        for k in scrape_keys:
            job[k] = int(job[k])
        jobs.save_job(job)
    return jsonify({"ok": True, "jobs": [_job_row(x) for x in jobs.list_jobs()]})


@bp_import.post("/api/jobs/delete")
@admin_required
def job_delete():
    jobs.delete_job(_body().get("id", ""))
    return jsonify({"ok": True, "jobs": [_job_row(x) for x in jobs.list_jobs()]})



# ==========================================================================
# ===== 元 web/mail_bp.py
# メール設定の画面。
#
# 送信サーバ（ホスト・ポート・タイムアウト）と、誰から誰に送ってよいかを決める。
# env の値は初期値として使い、画面から保存したものが優先される。
#
# 暗号化と認証は社内リレー前提（なし）なので画面には出さない。必要な環境では
# env の SMTP_SECURITY / SMTP_USER / SMTP_PASSWORD で指定する。
# 閲覧・変更ともに管理者のみ。
# ==========================================================================
from flask import Blueprint, g, jsonify, render_template, request

import mailer


bp_mail = Blueprint("mail", __name__)


@bp_mail.get("/mail", endpoint="index")
@admin_required
def mail_index():
    return render_template("mail.html", status=mailer.mail_status(),
                           log=mailer.sent_log(20))


@bp_mail.get("/api/mail/settings")
@admin_required
def get_settings():
    return jsonify({**mailer.mail_status(), "editable": True,
                    "log": mailer.sent_log(20)})


@bp_mail.post("/api/mail/settings")
@admin_required
def post_settings():
    """送信サーバ・差出人・宛先の許可リストを保存する。"""
    try:
        mailer.save_settings(_body(), user=g.user.username)
    except mailer.MailError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, **mailer.mail_status()})


# ==========================================================================
# ===== 元 web/models_bp.py
# モデル設定の画面（管理者のみ）。
#
# チャット画面のプルダウンに出す候補・既定のモデル・画像を扱えるモデルの
# 判定キーワードを決める。ここで候補から外したモデルは、既にそれを選んで
# いた利用者も使えなくなり、既定のモデルに戻る。
# ==========================================================================
from flask import Blueprint, g, jsonify, render_template, request

import db
import models


bp_models = Blueprint("models", __name__)


def _scope():
    """文脈の使用量を測るための基準。

    上限は全員に効くので、見せる数字は「いちばん重いとき」＝全DBを選んだ場合に
    そろえる。管理者本人の選択で測ると、人によって見える数字が変わってしまう。
    """
    return build_scope({f.name: [] for f in db.list_db_files()})


@bp_models.get("/models", endpoint="index")
@admin_required
def models_index():
    return render_template("models.html", status=models.admin_status(scope=_scope()))


@bp_models.get("/api/models/admin")
@admin_required
def get_admin():
    return jsonify(models.admin_status(refresh=request.args.get("refresh") == "1",
                                       scope=_scope()))


@bp_models.post("/api/models/admin")
@admin_required
def post_admin():
    try:
        models.save_admin(_body(), user=g.user.username)
        return jsonify({"ok": True, **models.admin_status(scope=_scope())})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


# ==========================================================================
# ===== 元 web/knowledge_bp.py
# ナレッジベース（LightRAG環境）の管理画面と、利用者ごとの検索設定。
#
# 画面は2か所に分かれている。
#   「ナレッジベース」画面（管理者）… どの環境を登録するか。全員に効く
#   チャットのサイドバー（各自）    … そのうちどれを検索するか・検索の効き方
#
# 管理者が無効にした環境は、チャットの一覧にそもそも出ない。
# 逆に、利用者が外しただけの環境は他の人の検索対象には残る。
# ==========================================================================
from flask import Blueprint, g, jsonify, render_template, request

import prefs
import rag


bp_knowledge = Blueprint("knowledge", __name__)


# =============================================================================
# 管理画面（登録・接続テスト）
# =============================================================================

@bp_knowledge.get("/knowledge", endpoint="index")
@admin_required
def knowledge_index():
    return render_template("knowledge.html", bases=rag.kb_list(),
                           defaults=rag.rag_defaults(),
                           fields=rag.rag_form_fields())


@bp_knowledge.post("/api/knowledge")
@admin_required
def knowledge_add():
    d = _body()
    try:
        rag.kb_add(name=d.get("name"), base_url=d.get("base_url"),
                   api_key=d.get("api_key") or "",
                   description=d.get("description") or "",
                   enabled=bool(d.get("enabled", True)))
    except rag.RegistryError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "bases": rag.kb_list()})


@bp_knowledge.post("/api/knowledge/<kb_id>")
@admin_required
def knowledge_update(kb_id):
    d = _body()
    fields = {k: d[k] for k in ("name", "base_url", "description", "enabled", "api_key",
                                "clear_api_key")          # キーを外す指示（空欄は据え置き）
              if k in d}
    try:
        rag.kb_update(kb_id, **fields)
    except rag.RegistryError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True, "bases": rag.kb_list()})


@bp_knowledge.post("/api/knowledge/<kb_id>/delete")
@admin_required
def knowledge_delete(kb_id):
    try:
        gone = rag.kb_delete(kb_id)
    except rag.RegistryError as e:         # 登録簿が読めない。書かずに理由を返す
        return jsonify({"error": str(e)}), 409
    if not gone:
        return jsonify({"error": "対象のナレッジベースが見つかりません。"}), 404
    return jsonify({"ok": True, "bases": rag.kb_list()})


@bp_knowledge.post("/api/knowledge/<kb_id>/test")
@admin_required
def knowledge_test(kb_id):
    """接続テスト。

    つながらないのは「この画面で確かめたい結果」であってAPIの失敗ではないので、
    200 に ok:false を載せて返す。500 にすると、画面側はネットワークの不調と
    区別できず、原因の文面も出せない。
    """
    try:
        return jsonify(rag.kb_test(kb_id))
    except rag.RegistryError as e:
        return jsonify({"error": str(e)}), 404
    except rag.RagError as e:
        return jsonify({"ok": False, "error": str(e)})
    except Exception as e:                       # 想定外でも画面には理由を出す
        return jsonify({"ok": False, "error": f"接続テストでエラー: {e}"})


@bp_knowledge.get("/api/knowledge/<kb_id>/key")
@admin_required
def knowledge_key(kb_id):
    """APIキーの実値を返す（「表示」ボタン）。

    一覧に埋め込まないのは、管理画面を開くたびにキーがHTMLとして流れ、
    キャッシュやソース表示に残るため。押されたときだけ取りに行く。
    """
    env = rag.kb_get(kb_id, include_secrets=True)
    if env is None:
        return jsonify({"error": "対象のナレッジベースが見つかりません。"}), 404
    return jsonify({"ok": True, "api_key": env.get("api_key") or ""})


# =============================================================================
# 利用者ごとの検索対象と検索設定（チャットのサイドバー）
# =============================================================================

def knowledge_prefs_payload() -> dict:
    """チャット画面のサイドバーに渡す一式。"""
    off = set(rag.rag_excluded_ids(g.user))
    return {
        "bases": [{"id": e["id"], "name": e["name"],
                   "description": e.get("description") or "",
                   "on": e["id"] not in off}
                  for e in rag.kb_enabled()],
        "settings": rag.rag_user_settings(g.user),
        "defaults": rag.rag_defaults(),
        "fields": rag.rag_form_fields(),
    }


def _all_table_names() -> set:
    """いま実在する表・ビューの名前（サイドバーに出ている顔ぶれ）。"""
    known = set()
    for f in db.list_db_files():
        known |= set(catalog.profile_db(f)["tables"].keys())
    return known


@bp_chat.get("/api/tables/prefs")
@login_required
def tables_prefs_status():
    """開いたままの画面が「顔ぶれが変わっていないか」を確かめるための口。

    表の改名・削除・追加は、別のタブや管理者の操作で起きる。画面は読み込み時の
    一覧を持ち続けるので、これを見て変わっていたら読み直してもらう。
    """
    return jsonify({"ok": True, "names": sorted(_all_table_names()),
                    "off": rag.excluded_tables(g.user)})


@bp_chat.post("/api/tables/prefs")
@login_required
def tables_prefs_save():
    """分析の対象から外した表を保存する（利用者ごと）。"""
    d = _body()
    known = _all_table_names()
    # 画面が持っている顔ぶれ（known）が今と違うなら保存しない。
    # そのまま保存すると、改名を知らない画面が古い名前の一覧を書き戻し、
    # 改名後の表が「対象に入っている」状態に勝手に戻る（外したつもりが外れない）
    shown = d.get("known")
    if isinstance(shown, (list, tuple)) and set(str(t) for t in shown) != known:
        return jsonify({
            "error": "この画面を開いたあとに、表の一覧が変わりました"
                     "（追加・改名・削除）。画面を読み直してから選び直してください。",
            "stale": True, "names": sorted(known)}), 409
    # いま実在する表だけ残す。消えた表の名前を持ち続けても意味がない
    off = d.get("off") or []
    if not isinstance(off, (list, tuple)):
        return jsonify({"error": "外す表の指定が正しくありません。"}), 400
    prefs.set_value(g.user, "tables_off",
                    [str(t) for t in off if str(t) in known])
    return jsonify({"ok": True, "off": rag.excluded_tables(g.user)})


@bp_knowledge.post("/api/knowledge/prefs")
@login_required
def knowledge_prefs_save():
    d = _body()
    if "off" in d:
        # 実在するidだけ残す。消えた環境のidを持ち続けても意味がなく、
        # 同じidが再利用されることもない。
        # ただし登録簿が壊れて読めないときは保存しない。読めない＝0件と取り違えると、
        # 外していた文書がすべて「実在しない」扱いになり、除外設定が全部消える
        known = rag.kb_ids_or_none()
        if known is None:
            return jsonify({"error": "ナレッジベースの登録簿が読めないため、いまは保存できません。"
                                     "管理者に知らせてください（外している文書の設定はそのまま残っています）。"}), 503
        off = d.get("off") or []
        if not isinstance(off, (list, tuple)):
            return jsonify({"error": "外す文書の指定が正しくありません。"}), 400
        prefs.set_value(g.user, "rag_off",
                        [str(i) for i in off if str(i) in known])
    if "settings" in d:
        try:
            cleaned = rag.rag_validate_settings(d.get("settings") or {})
        except (ValueError, TypeError) as e:
            return jsonify({"error": str(e)}), 400
        # 初期値と同じ項目は保存しない。管理者が env の既定を変えたとき、
        # 明示的に設定を変えていない利用者はその新しい既定に追随する。
        base = rag.rag_defaults()
        prefs.set_value(g.user, "rag_settings",
                        {k: v for k, v in cleaned.items() if v != base.get(k)})
    return jsonify({"ok": True, **knowledge_prefs_payload()})


# ==========================================================================
# ===== 元 web/table_bp.py
# テーブル全体を見る画面。
#
# サンプル行（先頭数行）だけでは「本当にこのテーブルでよいか」が分からないので、
# 中身を1ページずつ辿れる読み取り専用のビューアを別タブで開けるようにする。
#
# ・読むのは db.connect_ro（読み取り専用接続）だけ。書き込みの経路は持たない。
# ・行数が多いテーブルでも落ちないよう、常にサーバ側で LIMIT/OFFSET を付けて返す。
# ・絞り込みは全列を文字として LIKE する素朴なもの。値はプレースホルダで渡す
#   （列名は実在する列名と照合してからでないと SQL に入れない）。
# ==========================================================================
import json

from flask import Blueprint, jsonify, render_template, request

import catalog
import db


# =============================================================================
# ===== 利用状況（管理者のみ）
# 「誰が・何を・どれだけ・どう使ったか」を見る画面。
#
# 集計そのものは既にある（元 usage.py の analyze）。この節が足すのは
#   - その結果を表とグラフで見せる画面
#   - 全利用者のチャット履歴を読む口
#   - 見ているものをそのまま Excel に出す口
# だけで、数え方は増やさない（チャットの analyze_usage と同じ数字が出る）。
#
# 他人の質問文がそのまま見えるので、入口は管理者だけに開ける。
# =============================================================================

bp_usage = Blueprint("usage", __name__)

#: 画面のタブ。キーは usage.METHODS のもの＋imports。
#: レポートは集計ではなく読み物なので、画面も専用の枠で描く。
USAGE_DOC_VIEWS = {"report"}

#: 要望の一覧に並べる上限。多すぎると読まれない。
MAX_REQ = 60

#: 左は「ニーズを読む」、右は「健康診断」。sep で帯に区切りを入れる。
USAGE_VIEWS = [
    {"key": "requests",  "label": "要望"},
    {"key": "premises",  "label": "前提の地図"},
    {"key": "report",    "label": "レポート", "doc": True},
    {"key": "summary",   "label": "全体像", "sep": True},
    {"key": "users",     "label": "利用者"},
    {"key": "trend",     "label": "推移"},
    {"key": "tools",     "label": "使われた機能"},
    {"key": "databases", "label": "使われたデータ"},
    {"key": "errors",    "label": "失敗"},
    # AI への呼び出しで使ったトークン（入力・うちキャッシュ・出力）。記録は brain._create が
    # 月ごとの data/token_usage/YYYY-MM.jsonl に書く。社内文書の検索（LightRAG）側の分は見えない
    {"key": "tokens",    "label": "トークン"},
    # 取り込みの記録はカタログ画面の「更新履歴」で見られるので、ここには出さない
    # （集計そのものは残してあり、チャットの analyze_usage からは今も呼べる）。
    # 質問は「チャット履歴」と1つのタブにまとめている（質問→その会話を開く）。
    # 集計としては残す（Excel出力もこのキーで作る）が、単独のタブは出さない。
    {"key": "questions", "label": "質問・履歴", "merged": True},
]

#: 期間の指定の上限（日）。これより大きい値は「全期間」と同じ扱いにする。
#: 上限を入れないと、datetime の引き算があふれて 500 になる。
USAGE_MAX_DAYS = 3650


def _usage_days(value) -> int:
    """画面から来た日数を、0〜上限に収める。負の数は「全期間」と同じ0にする。"""
    try:
        return max(0, min(int(value or 0), USAGE_MAX_DAYS))
    except (TypeError, ValueError):
        return 0


#: 期間の選択肢。None は全期間。
USAGE_RANGES = [{"days": 7, "label": "直近7日"}, {"days": 30, "label": "直近30日"},
                {"days": 90, "label": "直近90日"}, {"days": 0, "label": "全期間"}]


def usage_users() -> list[str]:
    """会話ファイルを持っている利用者の一覧。"""
    root = Path(config.USER_META_DIR)
    if not root.exists():
        return []
    return sorted(d.name for d in root.iterdir()
                  if d.is_dir() and (d / "chats").exists())


def _usage_result(method: str, days, user):
    """集計を1つ実行して、画面が使う形に整える。"""
    # パーソナライズは core 側にあるので、こちらで作る。
    # 戻り値の形は usage.analyze と同じなので、表示もExcel出力もこの先は共通。
    if method == "premises":
        res = premises_report(user=user or None)
    elif method == "requests":
        res = requests_report(days=days or None, user=user or None)
    elif method == "tokens":
        res = usage.tokens_report(days=days or None, user=user or None)
    else:
        res = usage.analyze(method, days=days or None, user=user or None)
    # 失敗タブは「止まった失敗」だけを拾う。動いたのに違っていた方を足す
    if method == "errors":
        res = _usage_add_silent(res, days or None, user or None)
    # 「使われた機能」には、定着したもの（ロボット・ツール・ビュー・例文）を足す。
    # 中身が core 側にあるので、集計側（usage）では作れない
    if method == "tools":
        res = _usage_add_settled(res, user or "")
    return {"title": res.get("title") or "", "notes": res.get("notes") or [],
            # 表の名前は集計側が name で返す。画面は title を見るので、ここで揃える
            # （揃えないと「推移」のように表が3つ並ぶタブで、どれが何か分からない）
            "tables": [{"title": t.get("title") or t.get("name") or "",
                        "columns": list(t.get("columns") or []),
                        "rows": [list(r) for r in (t.get("rows") or [])],
                        # 1列目が長い文の表はグラフにしても読めない。表ごとに切れるようにする
                        "chart": t.get("chart", True)}
                       for t in (res.get("tables") or [])]}


@bp_usage.get("/usage", endpoint="index")
@admin_required
def usage_index():
    return render_template("usage.html", views=USAGE_VIEWS,
                           ranges=USAGE_RANGES, users=usage_users())


@bp_usage.get("/api/usage/report")
@admin_required
def usage_report():
    method = (request.args.get("method") or "summary").strip()
    if method in USAGE_DOC_VIEWS or method not in {v["key"] for v in USAGE_VIEWS}:
        return jsonify({"error": "その集計はありません。"}), 400
    days = _usage_days(request.args.get("days"))
    try:
        return jsonify(_usage_result(method, days, str(request.args.get("user") or "").strip()))
    except Exception as e:
        return jsonify({"error": f"集計に失敗しました: {e}"}), 500


def _qa_pairs(log: list, created: str) -> list[dict]:
    """会話の表示物から「質問と、その回答」の対を作る。

    回答は、その質問の後・次の質問の前に出た AI の文章をつなげたもの。
    表・グラフ・ファイルは本文を持たないので、種類だけを [表] のように残す
    （何をして答えたのかが1行で分かるようにするため）。
    """
    marks = {"table": "［表］", "chart": "［グラフ］", "sql": "［SQL］",
             "file": "［ファイル］", "error": "［失敗］"}
    out: list[dict] = []
    cur: dict | None = None
    for x in log:
        role, kind = x.get("role") or "", x.get("kind") or ""
        if role == "user" and kind == "text":
            if cur:
                out.append(cur)
            cur = {"at": str(x.get("at") or created)[:16].replace("T", " "),
                   "text": str(x.get("content") or "")[:500], "answer": "", "marks": []}
            continue
        if cur is None:
            continue                       # 最初の質問より前のものは、誰の答えでもない
        if role == "assistant" and kind == "text" and x.get("content"):
            cur["answer"] = (cur["answer"] + " " + str(x["content"])).strip()[:1000]
        elif kind in marks and marks[kind] not in cur["marks"]:
            cur["marks"].append(marks[kind])
    if cur:
        out.append(cur)
    return out


@bp_usage.get("/api/usage/chats")
@admin_required
def usage_chats():
    """全利用者の会話一覧（質問と回答つき）。"""
    days = _usage_days(request.args.get("days"))
    try:
        out = _chat_rows(days, str(request.args.get("user") or "").strip())
    except Exception as e:      # 画面はJSONを待っている。500のHTMLを返すと画面ごと壊れる
        return jsonify({"error": f"会話の一覧を作れませんでした: {e}"}), 500
    return jsonify({"chats": out[:500], "total": len(out)})


_QA_COLUMNS = ["日時", "利用者", "会話ID", "会話", "質問", "回答", "押された評価"]


#: Excelに出す「質問と回答」の明細の上限。会話が増えるといくらでも伸びるため。
QA_MAX_ROWS = 5000


def _qa_rows(days: int, who: str) -> list[list]:
    """「質問と回答」1行ぶんの配列（_QA_COLUMNS と同じ並び）。Excelの2箇所で使う。"""
    return [[q["at"], c["user"], c["id"], c["title"] or "（無題）", q["text"],
             (" ".join(q["marks"]) + " " + q["answer"]).strip(),
             "、".join(q.get("fb") or [])]
            for c in _chat_rows(days, who)
            for q in c["questions"]][:QA_MAX_ROWS]


#: 押された評価の印。質問・履歴の行に出す（言い方は usage 側と1つに揃える）。
_FB_MARKS = usage.FEEDBACK_KINDS


def _fb_by_turn(days: int, who: str) -> dict:
    """(会話ID, 質問番号) -> 押された評価の並び。質問・履歴の行に印を出すため。"""
    out: dict = {}
    for r in usage.feedback_read(days=days or None, user=who or None):
        cid, turn = str(r.get("chat_id") or ""), r.get("turn")
        if not cid or not isinstance(turn, int):
            continue
        label = _FB_MARKS.get(str(r.get("kind") or ""))
        if not label:
            continue
        got = out.setdefault((cid, turn), [])
        if label not in got:
            got.append(label)
    return out


def _chat_rows(days: int, who: str) -> list[dict]:
    """会話1本を1レコードに畳む（質問と回答の対つき）。画面とExcelで共用。"""
    fb = _fb_by_turn(days, who)
    limit = datetime.now() - timedelta(days=days) if days else None
    out = []
    root = Path(config.USER_META_DIR)
    for f in sorted(root.glob("*/chats/*.json"), reverse=True):
        if f.name == "index.json":
            continue
        owner = f.parent.parent.name
        # 他の集計（collect / feedback_read）は大小を区別しない。ここだけ区別すると、
        # 同じ条件のExcelの中で集計シートと明細シートの母数が食い違う
        if who and owner.lower() != str(who).lower():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue                       # 壊れた1本で一覧を止めない
        created = str(data.get("created_at") or "")
        if limit and created and created[:19] < limit.strftime("%Y-%m-%dT%H:%M:%S"):
            continue
        log = data.get("render_log") or []
        title = data.get("title") or ""
        asked = [x for x in log if x.get("role") == "user" and x.get("kind") == "text"]
        out.append({
            "id": data.get("id") or f.stem, "user": owner, "title": title,
            "created_at": created[:16].replace("T", " "),
            "turns": len(asked),
            "errors": sum(1 for x in log if x.get("kind") == "error"),
            "last_at": str((log[-1].get("at") if log else "") or "")[:16].replace("T", " "),
            # 質問と、その質問に対する回答の対。画面はこれを1行として表に出す。
            # 押された評価があれば印を添える（どの質問で何が押されたかが、改善の入口になる）
            "questions": [{**q, "fb": fb.get((str(data.get("id") or f.stem), i), [])}
                          for i, q in enumerate(_qa_pairs(log, created)[:50])],
        })
    return out


@bp_usage.get("/api/usage/reports")
@admin_required
def usage_reports():
    """保存してあるレポートの一覧と、指定した1本の中身。"""
    name = (request.args.get("name") or "").strip()
    if name:
        rec = report_load(name)
        if rec is None:
            return jsonify({"error": "そのレポートはありません。"}), 404
        return jsonify(rec)
    return jsonify({"reports": report_list()})


@bp_usage.post("/api/usage/report-build")
@admin_required
def usage_report_build():
    """レポートを1本作る。**AIを1回だけ呼ぶ**ので、押したときにしか動かない。"""
    body = _body()
    days = _usage_days(body.get("days"))
    who = str(body.get("user") or "").strip()
    name = str(body.get("name") or "").strip()[:60] or datetime.now().strftime("%Y-%m")
    if not llm.is_configured():
        return jsonify({"error": "AIの設定が済んでいません。「モデル設定」を確認してください。"}), 400
    material = _report_material(days, who)
    try:
        out = brain.build_usage_report(material)
    except Exception as e:
        return jsonify({"error": f"レポートを作れませんでした: {e}"}), 502
    rec = report_save(name, out, days, who, g.user.username)
    print(f"[usage] レポート「{name}」を作りました（{g.user.username}）")
    return jsonify(rec)


@bp_usage.post("/api/usage/export")
@admin_required
def usage_export():
    """いま見ている条件のまま Excel にする。1つの集計＝1シート。"""
    body = _body()
    # 同じ集計を何度も並べられると、そのぶん全会話を読み直す。重複は落として数も切る
    methods = list(dict.fromkeys(
        m for m in (body.get("methods") or [])
        if m in {v["key"] for v in USAGE_VIEWS} and m not in USAGE_DOC_VIEWS
    ))[:len(USAGE_VIEWS)]
    if not methods:
        return jsonify({"error": "出力する集計が選ばれていません。"}), 400
    days = _usage_days(body.get("days"))
    who = str(body.get("user") or "").strip()
    labels = {v["key"]: v["label"] for v in USAGE_VIEWS}

    sheets = []
    for m in methods:
        # 「質問・履歴」タブは画面が質問と回答の表なので、その表をそのまま出す
        try:
            res = _usage_result(m, days, who)
        except Exception as e:
            return jsonify({"error": f"{labels[m]} の集計に失敗しました: {e}"}), 500
        if m == "questions":
            # 画面と同じもの（質問と回答の表）だけを出す。集計側の
            # 「直近の質問（最大40件）」はこの表に含まれるので重ねない
            sheets.append({"name": "質問と回答",
                           "columns": _QA_COLUMNS, "rows": _qa_rows(days, who),
                           "note": "／".join(res["notes"][:2])})
            continue
        for i, t in enumerate(res["tables"]):
            name = labels[m] + (f"-{i + 1}" if len(res["tables"]) > 1 else "")
            sheets.append({"name": name, "columns": t["columns"], "rows": t["rows"],
                           "note": "／".join(res["notes"][:2])})
    # 元データ（明細）も一緒に出す。集計の根拠をExcel側でも辿れるように、
    # どのタブの出力にも「質問と回答」と「会話」の明細を付ける
    # （質問・履歴タブでは質問と回答が本体なので、会話の明細だけ足す）。
    if "questions" not in methods:
        sheets.append({"name": "明細（質問と回答）",
                       "columns": _QA_COLUMNS, "rows": _qa_rows(days, who),
                       "note": "1行 = 1つの質問と、その回答。集計の元になった記録です。"})
    recs = usage.collect(days=days or None, user=who or None)
    conv_rows = [[(f"{r['created']:%Y-%m-%d %H:%M}" if r["created"] else ""),
                  r["user"], r["id"], r["title"] or "（無題）",
                  len(r["questions"]), r["sqls"], r["charts"], r["files"],
                  len(r["errors"]) + len(r["orphan_errors"]),
                  "、".join(sorted(set(r["tools"])))]
                 for r in recs]
    sheets.append({"name": "明細（会話）",
                   "columns": ["開始日時", "利用者", "会話ID", "会話", "質問数",
                               "SQL実行", "グラフ", "ファイル", "失敗", "使ったツール"],
                   "rows": conv_rows,
                   "note": "1行 = 1つの会話。集計はこの明細から数えています。"})


    cond = [labels[m] for m in methods]
    span = next((r["label"] for r in USAGE_RANGES if r["days"] == days), "全期間")
    try:
        data = excel.build_excel(sheets, title="利用状況 " + "・".join(cond))
    except Exception as e:
        return jsonify({"error": f"Excelの作成に失敗しました: {e}"}), 500
    fname = exports.safe_filename(f"利用状況_{span}" + (f"_{who}" if who else ""), "xlsx")
    token = _fs_put(data, fname, exports.XLSX_MIME, g.user.username)
    return jsonify({"ok": True, "url": f"/api/file/{token}", "filename": fname,
                    "sheets": len(sheets)})


bp_table = Blueprint("tableview", __name__)

PAGE_SIZES = (50, 100, 200, 500)
MAX_LIMIT = 500


def _w_qi(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _resolve(db_name: str, table: str):
    """DBファイルとテーブル名を確かめる。

    db は 'sales.db'（ファイル名）でも 'sales'（エイリアス）でも受ける。
    ER図やチャットからはエイリアスで来るため。
    """
    files = db.list_db_files()
    path = next((f for f in files if f.name == db_name), None)
    if path is None:
        path = next((f for f in files if db.alias_for(f) == db_name), None)
    if path is None:
        return None, None, f"DB '{db_name}' が見つかりません。"
    names = list((catalog.profile_db(path).get("tables") or {}).keys())
    if table not in names:
        return path, None, f"テーブル '{table}' が {path.name} にありません。"
    return path, table, None


@bp_table.get("/table", endpoint="index")
@login_required
def table_index():
    """別タブで開くビューア本体。中身は table.js が API から取ってくる。"""
    db_name = request.args.get("db") or ""
    table = request.args.get("table") or ""
    path, tname, err = _resolve(db_name, table)
    meta = catalog.load_meta(path) if path else {}
    tmeta = ((meta.get("tables") or {}).get(tname) or {}) if tname else {}
    return render_template(
        "table.html",
        nav="tableview",
        db_file=path.name if path else db_name,
        db_title=meta.get("title") or "",
        table=tname or table,
        description=tmeta.get("description") or "",
        error=err or "",
        page_sizes=list(PAGE_SIZES),
    )


def _like(text: str) -> str:
    """LIKE のワイルドカードを打ち消して、入力された文字そのものを探す。"""
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _filters_sql(raw: str, cols: list[str]) -> tuple:
    """列ごとの絞り込み（Excelのフィルターに相当）を WHERE 句にする。

    raw は画面から来るJSON:
      {"店舗コード": {"values": ["S01", null]},        … 選んだ値だけ（null は NULL 行）
       "売上金額":   {"op": ">=", "value": "100000"},  … 数の比較
       "顧客名":     {"op": "contains", "value": "商事"}}
    列名は実在するものだけを通し、値は必ずプレースホルダで渡す。
    """
    try:
        spec = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return "", [], {}
    if not isinstance(spec, dict):
        return "", [], {}

    OPS = {"=": "=", "!=": "<>", ">": ">", ">=": ">=", "<": "<", "<=": "<="}
    clauses, params, used = [], [], {}
    for col, f in spec.items():
        if col not in cols or not isinstance(f, dict):
            continue
        q = _w_qi(col)
        vals = f.get("values")
        if isinstance(vals, list) and vals:
            # 値の選択。NULL は IN で拾えないので別に足す
            plain = [v for v in vals if v is not None]
            parts = []
            if plain:
                parts.append(f"CAST({q} AS TEXT) IN ({', '.join('?' for _ in plain)})")
                params.extend(str(v) for v in plain)
            if any(v is None for v in vals):
                parts.append(f"{q} IS NULL")
            if parts:
                clauses.append("(" + " OR ".join(parts) + ")")
                used[col] = f
            continue
        op, value = str(f.get("op") or ""), f.get("value")
        if op in ("contains", "not_contains") and str(value or "") != "":
            neg = "NOT " if op == "not_contains" else ""
            clauses.append(f"CAST({q} AS TEXT) {neg}LIKE ? ESCAPE '\\'")
            params.append(_like(str(value)))
            used[col] = f
        elif op in OPS and str(value or "") != "":
            # 数として比較できるなら数で、無理なら文字で比べる
            try:
                num = float(value)
                clauses.append(f"CAST({q} AS REAL) {OPS[op]} ?")
                params.append(num)
            except (TypeError, ValueError):
                clauses.append(f"CAST({q} AS TEXT) {OPS[op]} ?")
                params.append(str(value))
            used[col] = f
        elif op == "empty":
            clauses.append(f"({q} IS NULL OR CAST({q} AS TEXT) = '')")
            used[col] = f
        elif op == "not_empty":
            clauses.append(f"({q} IS NOT NULL AND CAST({q} AS TEXT) <> '')")
            used[col] = f
    return (" AND ".join(clauses), params, used)


@bp_table.get("/api/table/rows")
@login_required
def rows():
    """1ページぶんの行。offset/limit・絞り込み・並べ替えはすべてサーバ側で行う。"""
    path, table, err = _resolve(request.args.get("db") or "", request.args.get("table") or "")
    if err:
        return jsonify({"error": err}), 404

    try:
        offset = max(0, int(request.args.get("offset") or 0))
        limit = int(request.args.get("limit") or 100)
    except ValueError:
        return jsonify({"error": "表示位置の指定が正しくありません。"}), 400
    limit = max(1, min(MAX_LIMIT, limit))
    q = (request.args.get("q") or "").strip()
    sort = request.args.get("sort") or ""
    desc = (request.args.get("dir") or "asc").lower() == "desc"

    conn = db.connect_ro(path)
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({_w_qi(table)})")]
        if sort and sort not in cols:        # 実在しない列名は SQL に入れない
            sort = ""
        conds, params = [], []
        if q:
            # 全列を文字として見て部分一致。数値列も CAST して同じ扱いにする
            conds.append("(" + " OR ".join(
                f"CAST({_w_qi(c)} AS TEXT) LIKE ? ESCAPE '\\'" for c in cols) + ")")
            params.extend([_like(q)] * len(cols))
        fsql, fparams, used = _filters_sql(request.args.get("filters") or "", cols)
        if fsql:
            conds.append(fsql)
            params.extend(fparams)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""

        total = conn.execute(f"SELECT COUNT(*) FROM {_w_qi(table)}").fetchone()[0]
        matched = (conn.execute(f"SELECT COUNT(*) FROM {_w_qi(table)}{where}", params).fetchone()[0]
                   if where else total)
        order = f" ORDER BY {_w_qi(sort)} {'DESC' if desc else 'ASC'}" if sort else ""
        cur = conn.execute(
            f"SELECT * FROM {_w_qi(table)}{where}{order} LIMIT ? OFFSET ?", [*params, limit, offset])
        data = [list(r) for r in cur.fetchall()]
    except Exception as e:                   # 壊れたDB・読めないテーブルでも画面は保つ
        return jsonify({"error": f"読み取りに失敗しました: {e}"}), 400
    finally:
        conn.close()

    return jsonify({"ok": True, "columns": cols, "rows": jsonable(data),
                    "total": total, "matched": matched,
                    "offset": offset, "limit": limit,
                    "sort": sort, "dir": "desc" if desc else "asc",
                    "filters": used})


@bp_table.get("/api/table/values")
@login_required
def values():
    """1列の値の一覧（Excelのフィルターで出る候補）。多い順に返す。

    種類が多すぎる列（IDなど）は全部返しても選べないので、上限で切って
    「絞り込んで探す」に誘導する（truncated で画面に伝える）。
    """
    path, table, err = _resolve(request.args.get("db") or "", request.args.get("table") or "")
    if err:
        return jsonify({"error": err}), 404
    column = request.args.get("column") or ""
    q = (request.args.get("q") or "").strip()
    limit = 300

    conn = db.connect_ro(path)
    try:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({_w_qi(table)})")]
        if column not in cols:
            return jsonify({"error": f"列 '{column}' がありません。"}), 404
        c = _w_qi(column)
        where, params = "", []
        if q:
            where = f" WHERE CAST({c} AS TEXT) LIKE ? ESCAPE '\\'"
            params = [_like(q)]
        kinds = conn.execute(f"SELECT COUNT(DISTINCT {c}) FROM {_w_qi(table)}").fetchone()[0]
        cur = conn.execute(
            f"SELECT {c} AS v, COUNT(*) AS n FROM {_w_qi(table)}{where} "
            f"GROUP BY v ORDER BY n DESC, v LIMIT ?", [*params, limit + 1])
        rows_ = cur.fetchall()
    except Exception as e:
        return jsonify({"error": f"値を読めませんでした: {e}"}), 400
    finally:
        conn.close()

    truncated = len(rows_) > limit
    return jsonify({"ok": True, "column": column, "kinds": kinds, "truncated": truncated,
                    "values": [{"value": jsonable(v), "count": n} for v, n in rows_[:limit]]})


# ==========================================================================
# ===== 元 web/api_bp.py
# 細々したAPI: 生成ファイルのダウンロードと plotly.js の配信。
# ==========================================================================
from pathlib import Path

from flask import Blueprint, Response, abort, g, send_file


bp_api = Blueprint("api", __name__)


@bp_api.post("/api/file/save-to-folder")
@login_required
def file_save_to_folder():
    """会話に出たファイルを、出力先フォルダの中の自分の名前のフォルダへ書く（AIは呼ばない）。"""
    token = str(_body().get("token") or "")
    item = _fs_get(token, g.user.username)
    if item is None:
        return jsonify({"error": "そのファイルはもう手元にありません。"
                                 "会話を開き直してから、もう一度押してください。"}), 404
    try:
        path, replaced = importer.save_to_user_folder(g.user, item["filename"], item["data"])
    except importer.ImportError_ as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"保存に失敗しました: {e}"}), 500
    print(f"[output] {g.user.username} → {path}")
    return jsonify({"ok": True, "path": str(path), "replaced": replaced})


@bp_api.get("/api/file/<token>")
@login_required
def download(token: str):
    item = _fs_get(token, g.user.username)
    if item is None:
        abort(404)
    from io import BytesIO
    return send_file(BytesIO(item["data"]), mimetype=item["mime"],
                     as_attachment=True, download_name=item["filename"])


@bp_api.get("/vendor/plotly.min.js")
def plotly_js():
    """plotly パッケージ同梱のJSをそのまま配る（CDNに出ない・オフラインで動く）。"""
    import plotly
    p = Path(plotly.__file__).parent / "package_data" / "plotly.min.js"
    if not p.exists():
        abort(404)
    return Response(p.read_bytes(), mimetype="application/javascript",
                    headers={"Cache-Control": "public, max-age=604800"})


# ==========================================================================
# ===== 元 web/__init__.py
# Flask アプリ本体（アプリファクトリ）。
#
# 画面まわりだけをここに置き、業務ロジックは既存モジュールをそのまま使う。
#   db / catalog / llm / tools / custom_tools / charts / exports / excel / analysis
#   auth / chats / importer / jobs / scheduler
#
# Streamlit 版との違いは「状態の持ち方」だけ。
#   Streamlit: st.session_state（プロセス内）
#   Flask    : サーバ側セッション + 会話の実体は chats.py（ファイル）
# ==========================================================================
import os
import secrets

from flask import Flask
from jinja2 import DictLoader

import auth
import config
import scheduler

_SECRET_FILE = config.BASE_DIR / ".flask_secret"


def _secret_key() -> str:
    """セッション署名鍵。再起動でログアウトさせないためファイルに保持する。"""
    env = os.getenv("FLASK_SECRET_KEY", "").strip()
    if env:
        return env
    if _SECRET_FILE.exists():
        return _SECRET_FILE.read_text(encoding="utf-8").strip()
    key = secrets.token_urlsafe(48)
    config.write_text_atomic(_SECRET_FILE, key)
    try:
        os.chmod(_SECRET_FILE, 0o600)
    except OSError:
        pass
    return key


def _ensure_default_db() -> None:
    """data/ に .db が無ければ、空のデータベースを用意する。

    このアプリはDBを常に1つだけ持つ設計で、利用者がDBを作る・選ぶという
    操作は存在しない。初回起動のここで受け皿を作っておけば、
    最初から「取り込む→テーブルが増える」だけの世界になる。
    """
    if db.list_db_files():
        return
    path = config.DATA_DIR / "データ.db"
    sqlite3.connect(path).close()          # 空ファイル＝SQLiteとして有効な空DB
    catalog.save_meta(path, {"title": "データ"})
    print(f"[app] 初回起動: 空のデータベースを用意しました（data/{path.name}）")


def _ensure_wal() -> None:
    """DBの書き込み方式を WAL にする（config.SQLITE_WAL）。

    既定の方式では、取り込みが書き込みをつかんでいる間、利用者の問い合わせは
    COMMIT まで待たされる（長い取り込みでは 30 秒を超えて database is locked になる）。
    WAL なら読み手は待たされない（実測 6.06 秒 → 0.02 秒）。
    設定は一度DBに書かれたら残るが、控えから戻したときに消えるので毎回入れ直す。
    ネットワーク共有では使えないので、切り替えられなければそのまま続ける。
    """
    if not getattr(config, "SQLITE_WAL", False):
        return
    for path in db.list_db_files():
        try:
            conn = sqlite3.connect(path, timeout=30)
            try:
                mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            finally:
                conn.close()
        except sqlite3.Error as e:
            print(f"[app] {path.name}: WAL に切り替えられませんでした（{e}）。"
                  "既定の方式で続けます（取り込み中は問い合わせが待たされます）。")
            continue
        if str(mode).lower() != "wal":
            print(f"[app] {path.name}: WAL に切り替えられませんでした（いまの方式: {mode}）。"
                  "ネットワーク共有フォルダでは使えません。config.SQLITE_WAL を False にしてください。")


def _warn_if_no_admin() -> None:
    """管理者が1人も居ない設定なら、起動時に知らせる。

    認証APIがグループを返さない構成では、管理者になれるのは auth.py の ADMIN_PASS で
    入る admin だけになる。これを設定し忘れると、カタログ・取り込み・モデル・メールの
    画面に誰も入れないまま動き続ける。気づけるのは「設定を直したいとき」なので、
    起動時に言う。
    """
    if auth.admin_enabled():
        return
    try:
        provider = auth.get_provider()
    except auth.AuthError:
        return
    if provider.name == "local":
        has_admin = any(auth.AUTH_ADMIN_GROUP in (u.get("groups") or [])
                        for u in (auth.load_users_file().get("users") or []))
        if has_admin:
            return
        how = "python core.py users add <ユーザー名> --admin で管理者を作るか、"
    else:
        # 認証APIがグループを返さないなら、ここに来た時点で管理者は現れない
        how = f"認証APIが '{auth.AUTH_ADMIN_GROUP}' グループを返すようにするか、"
    print(f"[auth] 警告: 管理者が1人も居ません。{how}"
          "auth.py の ADMIN_PASS を設定してください。"
          "このままではデータカタログ・データ取り込み・モデル設定・メール設定を"
          "誰も開けません（マイエージェントは使えます）。")


# --- デバッガは開かせない -----------------------------------------------------------
# デバッガが開いていると、例外が出たときにブラウザからこのサーバの Python を
# 実行できる。PINで守られているように見えるが、PINはユーザー名・MACアドレス・
# マシンIDから作る固定値で、同じ機械なら毎回同じものが出る。秘密にはならない。
#
# flask run は --debug も FLASK_DEBUG=1 も、アプリを読み込む前に
# os.environ["FLASK_DEBUG"] に落とす（Flask本体がそう書いている）。
# だから create_app の入口で見れば、コマンドの書き方に関係なく両方を断てる。

_TRUE = ("1", "true", "yes", "on", "t", "y")

_NO_DEBUG_MSG = (
    "\n[app] デバッグモードでは起動しません。\n"
    "  理由: デバッガが開くと、例外が出たときにブラウザからこのサーバの Python を\n"
    "        実行できます。PIN はユーザー名・MACアドレス・マシンIDから作る固定値で、\n"
    "        同じ機械なら毎回同じものが出るため、守りになりません。\n"
    "  断ったもの: flask run の --debug / --debugger と、環境変数 FLASK_DEBUG=1。\n"
    "  通常の起動: python core.py\n"
    "  詳しいエラーを見たいとき: core.py の DEBUG を True にして python core.py\n"
    "        （そのときは HOST も 127.0.0.1 にしてください）\n"
)

_NO_DEBUG_REMOTE = (
    "\n[app] DEBUG = True のまま、外から届くアドレスでは起動しません。\n"
    f"  いまの設定: HOST = {{host}}\n"
    "  デバッガが開くと、ブラウザからこのサーバの Python を実行できます。\n"
    "  手元で見るなら HOST = \"127.0.0.1\"、社内に出すなら DEBUG = False にしてください。\n"
)


def _is_loopback(host) -> bool:
    """自分のPCからしか届かないアドレスか。

    空文字を入れてはいけない。`app.run(host="")` は 0.0.0.0 と同じで、
    全てのネットワークから届く（loopback ではない）。
    """
    return str(host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


#: flask run がデバッガを開く口。--debug は環境変数に落ちるが、
#: --debugger は別の引数で、環境変数を通らない（Flask本体の作り）。
_DEBUG_ARGS = ("--debugger", "--debug")


def _refuse_debugger() -> None:
    """flask run の --debug / --debugger / FLASK_DEBUG=1 を断つ。

    --debug は環境変数 FLASK_DEBUG に落ちてからアプリが読み込まれるので、
    環境変数を見れば足りる。ところが --debugger は別の引数で、
    環境変数を通らずに use_debugger=True になる。だから引数も見る。
    """
    if str(os.environ.get("FLASK_DEBUG") or "").strip().lower() in _TRUE:
        raise SystemExit(_NO_DEBUG_MSG)
    if any(a in _DEBUG_ARGS for a in sys.argv[1:]):
        raise SystemExit(_NO_DEBUG_MSG)


def create_app() -> Flask:
    # デバッガは開かせない（flask run の --debug / FLASK_DEBUG=1 を断つ）。
    # どちらも同じ環境変数に落ちるので、ここ1か所で両方止まる
    _refuse_debugger()
    # 画面ファイル（HTML/CSS/JS）はファイルではなく本ファイル末尾の
    # TEMPLATES / STATIC_FILES から配る
    app = Flask(__name__, static_folder=None)
    app.jinja_loader = DictLoader(TEMPLATES)
    app.add_url_rule("/static/<path:filename>", endpoint="static",
                     view_func=_static_file)
    app.config.update(
        SECRET_KEY=_secret_key(),
        # 1回の送信の上限。取り込みの上限（IMPORT_MAX_FILE_MB。既定100MB）より小さいと、
        # 上限内のファイルなのに Flask が先に断り、日本語の案内ではなく素の英語エラーになる。
        # 余白（フォームの他の項目や複数選択）として 16MB 足しておく
        MAX_CONTENT_LENGTH=(config.IMPORT_MAX_FILE_MB + 16) * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        JSON_AS_ASCII=False,
    )

    app.register_blueprint(bp_auth)
    app.register_blueprint(bp_chat)
    app.register_blueprint(bp_robots)
    app.register_blueprint(bp_catalog)
    app.register_blueprint(bp_import)
    app.register_blueprint(bp_mail)
    app.register_blueprint(bp_models)
    app.register_blueprint(bp_knowledge)
    app.register_blueprint(bp_usage)
    app.register_blueprint(bp_table)
    app.register_blueprint(bp_api)

    app.before_request(load_user_into_context)
    app.teardown_request(_release_chat)      # 会話の鍵を必ず返す
    app.context_processor(inject_globals)

    _warn_if_no_admin()
    _ensure_default_db()
    _ensure_wal()                 # 取り込み中でも問い合わせが待たされないようにする

    @app.after_request
    def _no_html_cache(res):
        """画面のHTMLはキャッシュさせない。

        中身はログイン中の人・選択中のDB・カタログの現状で毎回変わるので、
        取っておいても正しくない。既定ではキャッシュ指定が付かず、ブラウザが
        独自の判断で古い画面を出すため、直したはずの表示が変わらないことがある。
        静的ファイル（CSS/JS）は ETag で更新を見ているのでそのまま。
        """
        if res.mimetype == "text/html":
            res.headers["Cache-Control"] = "no-store"
        return res

    @app.teardown_request
    def _release_locks(exc):
        """カタログの鍵を持ったまま終わっていたら放す。

        保存まで進まずに返る経路（入力の検査で 400、印のずれで 409、途中の例外）が
        あるので、リクエストの終わりで必ず放す。放さないと、以後その DB の保存が
        20 秒待ちののち「別の人が保存しています」になり続ける。
        """
        catalog.release_meta_locks()

    @app.errorhandler(_TurnError)
    def _turn_error_any(e: _TurnError):
        """送信を始められない理由（会話の鍵が取れない等）。

        bp_chat には同じものが登録済みだが、マイロボットの試運転は
        bp_catalog の口から同じ処理を通るので、そちらでは 500 になっていた。
        アプリ全体に登録して、どの口からでも理由が返るようにする。
        """
        return jsonify(e.payload), e.status

    @app.errorhandler(catalog.MetaBusy)
    def _meta_busy(e):
        """カタログの鍵が待ち時間内に取れなかった（誰かの保存が長引いている）。"""
        msg = str(e) or "いま別の人がカタログを保存しています。少し待ってから、もう一度お試しください。"
        if request.path.startswith("/api/"):
            return jsonify({"error": msg}), 503
        return msg, 503

    @app.errorhandler(sqlite3.OperationalError)
    def _db_busy(e):
        """取り込みや「結合を探す」と重なって書けなかったときは、500 ではなく理由を返す。

        書き込み側は 30 秒待ってから database is locked になる。画面には「少し待って
        もう一度」と出し、次の操作で消せるようにする。それ以外の SQLite のエラーは今までどおり。
        """
        if "locked" in str(e).lower():
            msg = ("いま別の処理（取り込みや「結合を探す」）がデータベースを使っています。"
                   "少し待ってから、もう一度お試しください。")
            if request.path.startswith("/api/"):
                return jsonify({"error": msg}), 503
            return msg, 503
        raise e

    # 定期取り込みの裏スレッド。Streamlit版と同じく cron 不要。
    # Flask では起動時に1回通るので、誰かがページを開くのを待たずに動き出す。
    global _flask_app
    _flask_app = app                          # マイロボットの定期実行（要求の外で動かす）に使う
    scheduler.start()
    return app


# ==========================================================================
# ===== 元 manage_users.py（CLI: python core.py users …）
# ==========================================================================
"""ローカル認証のユーザー管理（LDAP導入までの暫定アカウント用）。

  python core.py users list
  python core.py users add onoke --admin
  python core.py users passwd onoke
  python core.py users remove onoke

パスワードはプロンプトで入力する（画面に表示されない）。
保存されるのは PBKDF2-SHA256 のハッシュで、平文は保存しない。

社内LDAP認証APIに切り替えた後は、このファイルと auth_users.yaml は不要になる。
"""

import argparse
import getpass
import sys

import auth
import config


def _mu_find(users: list, username: str):
    for i, u in enumerate(users):
        if str(u.get("username", "")).lower() == username.lower():
            return i
    return -1


def _mu_ask_password(password: str | None) -> str:
    if password:
        print("警告: コマンドラインで渡したパスワードは履歴に残ります。", file=sys.stderr)
        return password
    p1 = getpass.getpass("パスワード: ")
    if not p1:
        sys.exit("パスワードが空です。")
    if p1 != getpass.getpass("パスワード（確認）: "):
        sys.exit("パスワードが一致しません。")
    return p1


def _mu_cmd_list(_args):
    users = auth.load_users_file().get("users") or []
    if not users:
        print("ユーザーは登録されていません。")
        return
    print(f"{'ユーザー名':<20} {'表示名':<20} グループ")
    for u in users:
        print(f"{u.get('username',''):<20} {u.get('display_name',''):<20} "
              f"{', '.join(u.get('groups') or []) or '-'}")


def _mu_cmd_add(args):
    data = auth.load_users_file()
    users = data.setdefault("users", [])
    if _mu_find(users, args.username) >= 0:
        sys.exit(f"'{args.username}' は既に存在します。パスワード変更は passwd を使ってください。")
    groups = [g.strip() for g in (args.groups or "").split(",") if g.strip()]
    if args.admin and auth.AUTH_ADMIN_GROUP not in groups:
        groups.append(auth.AUTH_ADMIN_GROUP)
    users.append({
        "username": args.username,
        "display_name": args.display_name or args.username,
        "password_hash": auth.hash_password(_mu_ask_password(args.password)),
        "groups": groups,
    })
    auth.save_users_file(data)
    print(f"追加しました: {args.username}"
          + (f"（{', '.join(groups)}）" if groups else ""))
    print(f"保存先: {auth.AUTH_USERS_FILE}")


def _mu_cmd_passwd(args):
    data = auth.load_users_file()
    users = data.get("users") or []
    i = _mu_find(users, args.username)
    if i < 0:
        sys.exit(f"'{args.username}' は存在しません。")
    users[i]["password_hash"] = auth.hash_password(_mu_ask_password(args.password))
    auth.save_users_file(data)
    print(f"パスワードを変更しました: {args.username}")


def _mu_cmd_remove(args):
    data = auth.load_users_file()
    users = data.get("users") or []
    i = _mu_find(users, args.username)
    if i < 0:
        sys.exit(f"'{args.username}' は存在しません。")
    users.pop(i)
    auth.save_users_file(data)
    print(f"削除しました: {args.username}")
    stopped = stop_robots_of(args.username)
    if stopped:
        print(f"※ この人のマイロボットの定期実行と自動送信を止めました（{len(stopped)}件）: "
              + "、".join(stopped))
    print("※ 個人カタログ・会話・マイロボット（data/users/配下）は残ります。不要なら手動で削除してください。")


def users_cli(argv=None):
    ap = argparse.ArgumentParser(description="ローカル認証のユーザー管理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="一覧").set_defaults(func=_mu_cmd_list)

    a = sub.add_parser("add", help="追加")
    a.add_argument("username")
    a.add_argument("--display-name", default="")
    a.add_argument("--groups", default="", help="カンマ区切り")
    a.add_argument("--admin", action="store_true",
                   help=f"管理者グループ({auth.AUTH_ADMIN_GROUP})に入れる")
    a.add_argument("--password", help="非対話で渡す（履歴に残るので非推奨）")
    a.set_defaults(func=_mu_cmd_add)

    p = sub.add_parser("passwd", help="パスワード変更")
    p.add_argument("username")
    p.add_argument("--password")
    p.set_defaults(func=_mu_cmd_passwd)

    r = sub.add_parser("remove", help="削除")
    r.add_argument("username")
    r.set_defaults(func=_mu_cmd_remove)

    args = ap.parse_args(argv)
    args.func(args)
    return 0


# ==========================================================================
# ===== 元 refresh.py（CLI: python core.py refresh …）
# ==========================================================================
"""定期取り込みをコマンドから実行する（cron / タスクスケジューラ用）。

  python core.py refresh              期限が来たジョブだけ実行
  python core.py refresh --all        期限に関係なく全部実行（手動のみのジョブも含む）
  python core.py refresh --job <ID>   1本だけ実行
  python core.py refresh --list       ジョブの一覧を表示するだけ

Linuxサーバでの設定例（15分おきに期限チェック）:
  */15 * * * * cd /opt/aiagent && .venv/bin/python core.py refresh >> /var/log/aiagent-refresh.log 2>&1

ジョブごとの間隔は画面（🗄 データ取り込み → 🔁 定期取り込み）で設定する。
cron は「期限が来ているか」を見に行くだけなので、cron 側は細かく回しておけばよい。

終了コード: 0=全部成功（または対象なし） / 1=1本でも失敗
"""

import argparse
import sys
from datetime import datetime


import jobs


def _rf_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _rf_show(job: dict) -> str:
    nxt = jobs.next_run_at(job)
    return (f"{job.get('name') or job['id']}"
            f" [{job.get('db_file')} / {job.get('table')}"
            f" / {jobs.MODES.get(job.get('mode'), job.get('mode'))}"
            f" / {jobs.interval_label(job.get('interval_minutes', 0))}]"
            + ("" if job.get("enabled", True) else " (停止中)")
            + (f" 次回 {nxt:%Y-%m-%d %H:%M}" if nxt else ""))


def refresh_cli(argv=None) -> int:
    ap = argparse.ArgumentParser(description="定期取り込みの実行")
    ap.add_argument("--all", action="store_true", help="期限に関係なく全ジョブを実行")
    ap.add_argument("--job", help="指定したIDのジョブだけ実行")
    ap.add_argument("--list", action="store_true", help="一覧表示のみ")
    args = ap.parse_args(argv)

    all_jobs = jobs.list_jobs()
    if args.list:
        if not all_jobs:
            print("ジョブは登録されていません。")
        for j in all_jobs:
            print(" ", j["id"], _rf_show(j))
        return 0

    if args.job:
        target = jobs.get_job(args.job)
        if target is None:
            print(f"ジョブが見つかりません: {args.job}", file=sys.stderr)
            return 1
        targets = [target]
    elif args.all:
        targets = [j for j in all_jobs if j.get("enabled", True)]
    else:
        targets = jobs.due_jobs()

    if not targets:
        print(f"[{_rf_stamp()}] 実行対象はありません。")
        return 0

    failed = 0
    for j in targets:
        res = jobs.run_job(j)
        mark = "OK " if res["ok"] else "NG "
        print(f"[{_rf_stamp()}] {mark}{_rf_show(j)} -> {res['message']}")
        if res["degraded"]:
            print(f"        ※ TEXTに落とした列: {', '.join(res['degraded'])}")
        if not res["ok"]:
            failed += 1
    print(f"[{_rf_stamp()}] {len(targets)}件中 {len(targets) - failed}件成功 / {failed}件失敗")
    return 1 if failed else 0


# ==========================================================================
# ===== 画面ファイル（元 templates/*.html と static/css・js）
# ==========================================================================
# 画面のHTML（Jinja2テンプレート）とCSS・JSの実体。別ファイルにせず
# ここに文字列で持ち、create_app() が DictLoader と /static ルートで配る。
# 編集したらサーバを再起動して反映（Pythonコードと同じ扱い）。
# 各項目は「# --- ファイル名 ---」のコメント行で区切ってある。

_STATIC_CACHE: dict = {}
#: 拡張子と Content-Type の対応。werkzeug が text/* には charset=utf-8 を足す
_STATIC_MIME = {".css": "text/css", ".js": "text/javascript"}


def _static_file(filename: str):
    """/static/<filename> の配信。ETag 付きで、変わっていなければ 304 を返す。"""
    ent = _STATIC_CACHE.get(filename)
    if ent is None:
        body = STATIC_FILES.get(filename)
        if body is None:
            abort(404)
        data = body.encode("utf-8")
        mime = _STATIC_MIME.get(os.path.splitext(filename)[1].lower(),
                                "application/octet-stream")
        ent = _STATIC_CACHE[filename] = (data, mime, hashlib.md5(data).hexdigest())
    data, mime, etag = ent
    res = Response(data, mimetype=mime)
    res.set_etag(etag)
    # 使う前に必ずサーバへ確かめさせる（変わっていなければ 304 で軽い）。URL には ?v= で版も付く
    res.headers["Cache-Control"] = "no-cache"
    return res.make_conditional(request)




# ==========================================================================
# ===== 起動（元 run.py）
# ==========================================================================
# 起動の設定はここだけで完結している（下の HOST / PORT / DEBUG）。
# env や環境変数は見ない。「ここに書いた値がそのまま使われる」ようにするため。
# 特に PORT は他のソフトが環境変数として設定していることがあり、それを読むと
# ここに 8000 と書いてあるのに違うポートで起動する、という事故が起きる。
#
# 待ち受けは waitress（1プロセス・マルチスレッドの本番用サーバ）。
# つまり開発も本番も同じ「python core.py」で起動できる。
# DEBUG = True にしたときだけ、エラー詳細が見える Flask 開発サーバに切り替わる。
#
# コマンドから直接起動したい場合は、下記も同等に使える（任意）。
# その場合 HOST / PORT はコマンド側で指定するので、ここの値は使われない。
#
#   waitress-serve --host=0.0.0.0 --port=8000 --threads=32 --call core:create_app
#   gunicorn -w 1 --threads 32 -b 0.0.0.0:8000 'core:create_app()'
#
# ワーカー（プロセス）は必ず 1 にすること。定期取り込みのスレッド（scheduler）が
# ワーカーの数だけ立ち、同じジョブを多重に実行してしまうため。
# 同時アクセス数を稼ぎたいときは、スレッド数（下の THREADS）で増やす。
#
# 回答の逐次表示（Server-Sent Events）を使うので、前段に nginx などを置く場合は
# そのパスだけバッファリングを切ること（proxy_buffering off;）。
# 切らないと、回答がまとめて届いて逐次表示にならない。

# --- 待ち受け先 -------------------------------------------------------------
# ここを書き換えれば起動先が変わる。
#
#   HOST = "0.0.0.0"    社内の他のPCからも開ける（本番はこちら）
#                       起動後は「サーバのIP:PORT」でアクセスする
#   HOST = "127.0.0.1"  起動したPCからだけ開ける（手元で試すとき）
#
# ポートが他のアプリと重なると起動に失敗する。その場合は PORT を変える。
HOST = "0.0.0.0"
PORT = 8000
# 同時にさばくリクエスト数（waitressのスレッド数）。
# 回答を流している間は1本を占有するので、「同時に答えを待てる人数」の上限でもある。
# 50人規模で、ピーク時に10人前後が同時に質問する想定の 32（スレッド自体は軽い）
THREADS = 32
# 同時に開いておける接続数（waitressの connection_limit。既定は100）。
# ブラウザは1人で数本の接続を開いたまま保つので、50人分で100を超えることがある。
# Windows の select() の上限（512）より下に留める
CONNECTIONS = 400

# エラー画面に詳細を出すか。本番では必ず False のままにすること。
# True にすると、ブラウザからサーバ上で任意のコードを実行できてしまう。
DEBUG = False

if __name__ == "__main__":
    # --- CLI（サーバは起動しない） ------------------------------------------
    if len(sys.argv) > 1:
        _cmd, _rest = sys.argv[1], sys.argv[2:]
        if _cmd == "users":
            sys.exit(users_cli(_rest))
        if _cmd == "refresh":
            sys.exit(refresh_cli(_rest))
        if _cmd == "selftest":
            sys.exit(_sql_guard_selftest())
        sys.exit(f"不明なコマンド: {_cmd}（users / refresh / selftest のどれか。"
                 "サーバ起動は引数なしの python core.py）")

    # DEBUG のまま社内に出すと、flask run --debug と同じ危険になる
    if DEBUG and not _is_loopback(HOST):
        raise SystemExit(_NO_DEBUG_REMOTE.format(host=HOST))

    app = create_app()
    if DEBUG:
        # デバッグ時だけ Flask 開発サーバ（エラー画面に詳細が出る）。
        # reloader を切っているのは、二重起動でスケジューラのスレッドが増えるのを避けるため
        app.run(host=HOST, port=PORT, debug=True,
                use_reloader=False, threaded=True)
    else:
        # 通常運転。waitress（本番用サーバ）で待ち受ける
        try:
            from waitress import serve
        except ImportError:
            print("[app] waitress が見つからないため、Flask開発サーバで起動します"
                  "（pip install -r requirements.txt で本番用サーバが入ります）")
            app.run(host=HOST, port=PORT, debug=False,
                    use_reloader=False, threaded=True)
        else:
            # flush: リダイレクト先がファイルだと serve() が先にブロックして
            # このメッセージがいつまでも書き出されないため
            print(f"[app] http://{HOST}:{PORT} で起動しました"
                  f"（waitress / threads={THREADS} / connections={CONNECTIONS}）", flush=True)
            serve(app, host=HOST, port=PORT, threads=THREADS, connection_limit=CONNECTIONS)
