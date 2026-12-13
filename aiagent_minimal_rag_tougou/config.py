"""アプリ全体の設定値。環境変数（env ファイル）から読み込む。

設定は プロジェクト直下の env ファイルに書く（ドット無し）。
中身は shell と同じ書き方でよい:

    export OPENAI_API_KEY="sk-..."
    export DATA_DIR="/home/user/data"

`export ` は python-dotenv が読み飛ばすので、
`source env` で shell に読ませることもできる。
"""
import os
import re
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
# カレントディレクトリがどこでも読めるように、まず実行位置の ./env、
# 次にこのファイルと同じ場所の env を見る（どちらか一方があればよい）。
load_dotenv("./env")
load_dotenv(BASE_DIR / "env")

# --- パス設定 ---------------------------------------------------------------
# 分析対象の .db ファイルを置くフォルダ。サイドカーの .meta.yaml も同居する。
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
# 自動プロファイルのキャッシュ置き場（自動生成・編集不可）
PROFILE_CACHE_DIR = DATA_DIR / ".profile_cache"

# --- 取り込み（Excel/CSV → SQLite） -----------------------------------------
# 取り込み元として「許可する」フォルダ。ここに置かれたファイルしか読まない。
# 画面からパスを打たせない・許可フォルダの外へ出さないための土台なので、
# 広いフォルダ（C:\ や / やユーザーフォルダ直下など）を指定しないこと。
#
# 開発はWindows・本番はLinuxのマウント先、といった使い分けを想定して、
# 区切りは環境によらず ";" と改行。Linux では ":" も使える
# （Windowsで ":" を区切りにすると "C:\..." のドライブレターと衝突するため使わない）。
#   Windows: IMPORT_DIRS=C:\shared\取込用;D:\data\csv
#   Linux  : IMPORT_DIRS=/mnt/real/real2;/mnt/real/real3
def _split_dirs(raw: str) -> list:
    parts = re.split(r"[;\n]" if os.name == "nt" else r"[;:\n]", raw)
    return [Path(p.strip()).expanduser() for p in parts if p.strip()]


IMPORT_DIRS = _split_dirs(os.getenv("IMPORT_DIRS") or str(BASE_DIR / "import"))
# 画面から追加したフォルダの保存先。env の IMPORT_DIRS と合わせたものが許可リストになる。
# env 側は画面から消せない（管理者が決めた土台として残す）。
IMPORT_DIRS_FILE = Path(os.getenv("IMPORT_DIRS_FILE",
                                  str(DATA_DIR / "import_dirs.yaml"))).expanduser()
# 画面からフォルダを追加できるようにするか。false なら env の指定だけになる。
IMPORT_DIRS_EDITABLE = (os.getenv("IMPORT_DIRS_EDITABLE", "true").strip().lower()
                        in ("1", "true", "yes", "on"))
# 手元のPCからファイルをアップロードして取り込めるようにするか。
# 既定は無効。取り込み元は「サーバの許可フォルダ」に一本化しておくほうが、
# 誰がどのファイルを入れたか追いやすく、定期取り込みにもそのまま載せられる。
IMPORT_ALLOW_UPLOAD = (os.getenv("IMPORT_ALLOW_UPLOAD", "false").strip().lower()
                       in ("1", "true", "yes", "on"))
IMPORT_EXTENSIONS = (".csv", ".tsv", ".txt", ".xlsx", ".xlsm")
IMPORT_MAX_FILE_MB = int(os.getenv("IMPORT_MAX_FILE_MB", "100") or 100)
IMPORT_MAX_ROWS = int(os.getenv("IMPORT_MAX_ROWS", "1000000") or 1000000)
IMPORT_PREVIEW_ROWS = 30         # 取り込み前に画面で見せる行数
# 探索の深さ。0 = 無制限（既定）。指定フォルダより下は全部見る。
IMPORT_SCAN_DEPTH = int(os.getenv("IMPORT_SCAN_DEPTH", "0") or 0)
# ネットワーク共有で件数が膨らんだときに画面が固まらないための上限。
IMPORT_MAX_FILES = int(os.getenv("IMPORT_MAX_FILES", "2000") or 2000)

# --- 定期取り込み -----------------------------------------------------------
# 取り込み設定（ジョブ）の保存先。全ユーザー共通（DBファイル自体が共通のため）。
# cron から `python core.py refresh` を動かすときは、アプリと同じ場所を指すこと。
IMPORT_JOBS_FILE = Path(os.getenv("IMPORT_JOBS_FILE",
                                  str(DATA_DIR / "import_jobs.yaml"))).expanduser()
# アプリ内スケジューラ。アプリを起動している間、裏で定期取り込みを回す。
# cron や常駐サービスを別に用意しなくてよい（画面を誰も開いていなくても動く）。
IMPORT_SCHEDULER = (os.getenv("IMPORT_SCHEDULER", "true").strip().lower()
                    in ("1", "true", "yes", "on"))
# 何秒おきに「期限が来たジョブがあるか」を見に行くか。
IMPORT_SCHEDULER_TICK_SEC = int(os.getenv("IMPORT_SCHEDULER_TICK_SEC", "60") or 60)
#: リアルタイム更新で失敗した版を、ファイルが変わらなくても試し直すまでの間隔（分）。
#: 失敗した版は質問のたびに読み直さないようにしているが、共有フォルダの瞬断・
#: 開いていたExcelの鍵など「待てば直る」失敗まで永久に避け続けると、ファイルを
#: 上書きし直すまで古い内容のまま答え続けてしまう。この間隔ごとに1回だけ試し直す。
IMPORT_REALTIME_RETRY_MINUTES = 10
#: 質問のときの取り込み直しで、書き換わったファイルが続いているとき、順番が来る前に別のプロセスで
#: 読んでおく数（＝ファイルを読む用のプロセスの数）。0 で使わない（順番が来てから、その場で読む）。
#: 読む用のプロセスは、書き換わったファイルが複数あると分かったときに初めて起動する。
#: サーバーの CPU の数 − 1 を超える分は使わない（アプリ本体の分を残す）。
#: 読む中身はその場で読むときと同じ部品（reader.py）なので、取り込まれる内容は変わらない。
IMPORT_READ_PARALLEL = 4
#: 読む用のプロセスを、使われないまま何秒たったら終了させるか。0 で終了させない（常駐）。
#: 待っている間は1つあたり約80MBのメモリを使う。終了したあとで使うときは起動に1秒ほどかかるが、
#: 起動は裏で行い、その間はその場で読むので、起動を待たせることはない。
IMPORT_READ_IDLE_SEC = 600
#: 順番が来る前に読んでおくファイルの、大きさの合計の上限（MB）。読んだ中身は書き込む順番が来るまで
#: メモリに置くので、大きなファイルを何個も先に読んでメモリを使いすぎないための歯止め。
#: これより大きいファイルは先に読まない（順番が来てから、その場で読む）。
IMPORT_READ_AHEAD_MB = 50
# 追記(append)時に付ける取得日時の列名
IMPORT_TIMESTAMP_COLUMN = os.getenv("IMPORT_TIMESTAMP_COLUMN", "取得日時").strip() or "取得日時"

# --- 出力先フォルダ（作ったファイルをサーバ上の決まった場所にも置く） ----------------
# 利用者が「フォルダに出力して」と頼んだとき、ここに書いたフォルダの中の
# 「利用者名」のフォルダへファイルを書く（無ければ作る）。画面から保存した値が優先。
# 空なら機能は出ない（ダウンロードだけ）。
OUTPUT_DIR = os.getenv("OUTPUT_DIR", "").strip()
OUTPUT_DIR_FILE = Path(os.getenv("OUTPUT_DIR_FILE",
                                 str(DATA_DIR / "output_dir.yaml"))).expanduser()

# --- マイロボットの決めごと -------------------------------------------------------
# 管理者メニュー → マイロボット で変えられる。ここは画面で保存する前の初期値。
ROBOT_MAX_PER_USER = int(os.getenv("ROBOT_MAX_PER_USER", "5") or 5)             # 1人あたりの登録上限
ROBOT_MIN_INTERVAL_HOURS = float(os.getenv("ROBOT_MIN_INTERVAL_HOURS", "12") or 12)  # 定期実行の最短の間隔（時間）。「いま試す」には効かない
ROBOT_MAX_STEPS = int(os.getenv("ROBOT_MAX_STEPS", "20") or 20)                  # 1つのロボットの手順数
ROBOT_WORKERS = int(os.getenv("ROBOT_WORKERS", "4") or 4)                        # 定期実行で同時に動かすロボットの数（1 で1本ずつ）
# マイロボットの「実行日で変わる値」の年度・四半期の区切り。年度の始まりの月（4 = 4月始まりで、4〜6月が第1四半期）。
# 年度は始まった年で呼ぶ（2026年4月〜2027年3月 = 2026年度）。
ROBOT_FISCAL_START_MONTH = 4
# マイロボットの「何をするロボットかの一言」を AI に書かせるとき、同時に頼む数の上限。登録やカードの
# 「AIで説明を作る」が重なっても AI に一度に頼みすぎない（溢れた分は「混んでいます」と断り、あとで押し直してもらう）。
ROBOT_SUMMARY_MAX_PARALLEL = 2
ROBOT_SETTINGS_FILE = Path(os.getenv("ROBOT_SETTINGS_FILE",
                                     str(DATA_DIR / "robot_settings.yaml"))).expanduser()

# --- 要望と評価の記録 ---------------------------------------------------------------
# 「応えられなかった」「この答えは違う」を1行ずつ溜める場所。
# 会話ファイルとは別にするのは、利用者が会話を消しても要望を残すため。
FEEDBACK_FILE = Path(os.getenv("FEEDBACK_FILE",
                               str(DATA_DIR / "feedback.jsonl"))).expanduser()
# 読み込む上限（行）。古いものから捨てずに全部残すが、読むのはここまで。
FEEDBACK_MAX_READ = int(os.getenv("FEEDBACK_MAX_READ", "20000") or 20000)

# --- トークンの記録 ---------------------------------------------------------------------
# AI への呼び出し1回ごとに「入力・うちキャッシュ・出力」のトークン数を1行ずつ残す場所。
# 月ごとに1ファイル（YYYY-MM.jsonl）。利用状況の「トークン」タブが読む。
# 会話ファイルとは別に持つのは要望・評価の記録と同じ理由（会話を消しても使った量は残す）。
# 統合.db には入れない（カタログに載って AI に見える表になり、プロンプトも太る）。
TOKEN_USAGE_DIR = DATA_DIR / "token_usage"

# --- パーソナライズ（利用者について、会話から自動で覚える） ---------------------------
# 回答のあとにもう1回AIを呼び、「次回以降の質問でも使える前提・好み・期間」を本文（1つのテキスト）に
# 書き足して data/users/<利用者>/memory.yaml に残す。次の質問からシステムプロンプトに載る。
# 利用者は「パーソナライズ」の画面で直す・止めることができる。
# 管理者メニュー → パーソナライズ で変えられる。ここは画面で保存する前の初期値。
# 真偽値は、ほかの設定（IMPORT_SCHEDULER など）と同じく「1/true/yes/on のときだけ ON」で読む。
# 既定は "1" なので、書いていない・正しく書いているときの動きは変わらない。
# 変わるのは書き間違えたとき（例: "flase"）で、黙って ON のままにならず OFF に倒れる
MEMORY_ENABLED = os.getenv("MEMORY_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")
MEMORY_MAX_CHARS = int(os.getenv("MEMORY_MAX_CHARS", "2000") or 2000)   # 本文の文字数（1つのテキスト）
# 書き直しに使うモデル。空なら回答と同じモデル。安いモデルにすると1質問あたりの追加費用を抑えられる
MEMORY_MODEL = os.getenv("MEMORY_MODEL", "").strip() or None
# 書き直し（AIに頼む）を同時に何本まで走らせるか。回答のたびに1本立つので、
# 50人が一斉に質問すると、上限が無いとAIへの問い合わせが積み上がり、
# レート制限に当たって「利用者が待っている回答」まで遅くなる。
# 溢れた分はその回は見送る（次の回答でまた呼ばれるので、1回遅れても困らない）。
MEMORY_MAX_PARALLEL = 4
# 管理者メニュー → パーソナライズ で保存した値（上の3つの初期値を上書きする）
MEMORY_SETTINGS_FILE = Path(os.getenv("MEMORY_SETTINGS_FILE",
                                      str(DATA_DIR / "memory_settings.yaml"))).expanduser()

# --- 画面の決めごと（会話の中の枠を畳むか） ------------------------------------------
# ちょっとした質問でも、SQLの枠・社内文書の検索・登録の提案カードが答えの上に積まれる。
# 畳んで1行にしておき、押した人だけに開く。どれを畳むかは管理者が決める（全員共通）。
# 管理者メニュー → 画面 で変えられる。ここは画面で保存する前の初期値。
def _flag(name: str, default: str) -> bool:
    # ほかの設定と同じ読み方（1/true/yes/on のときだけ ON。上の MEMORY_ENABLED の説明を参照）
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


CHAT_FOLD_SQL = _flag("CHAT_FOLD_SQL", "1")              # SQLの枠（SQL本文・解説・正誤）
CHAT_FOLD_SOURCES = _flag("CHAT_FOLD_SOURCES", "1")      # 社内文書の検索（出典の一覧）
CHAT_FOLD_PROPOSALS = _flag("CHAT_FOLD_PROPOSALS", "1")  # 用語集・例文への登録の提案カード
# 管理者メニュー → 画面 で保存した値（上の3つの初期値を上書きする）
CHAT_DISPLAY_FILE = Path(os.getenv("CHAT_DISPLAY_FILE",
                                   str(DATA_DIR / "chat_display.yaml"))).expanduser()

# --- Webスクレイピングで取り込む ---------------------------------------------
# scrapers/ に置いた Python ファイル（fetch(out_dir) を定義したもの）を実行し、
# 出来た Excel/CSV を表に入れる。取得したファイルは表に入れたら消す（サーバに残さない）。
# 画面で選べるのはこのフォルダ直下の .py だけ（パスは打たせない）。
SCRAPER_DIR = Path(os.getenv("SCRAPER_DIR", str(BASE_DIR / "scrapers"))).expanduser()
# 1回の実行に許す時間（秒）の既定。登録した設定ごとに画面から変えられる。
SCRAPER_TIMEOUT_SEC = int(os.getenv("SCRAPER_TIMEOUT_SEC", "300") or 300)
# 全件入れ替えの設定で、チャットの質問に応じて取得し直すときの最小間隔（分）の既定。
# 前回の実行からこの時間が経っていなければ、前回取り込んだ内容で答える。
# 0 にすると質問のたびに取りに行く（相手サイトへの負荷と待ち時間に注意）。
SCRAPER_MIN_INTERVAL_MIN = int(os.getenv("SCRAPER_MIN_INTERVAL_MIN", "30") or 30)

# --- 更新履歴 ---------------------------------------------------------------
# 「いつ・どこから・何行入ったか」の記録。ジョブ定義側は直前の1回しか持たないので、
# さかのぼって追えるように別ファイルに追記していく（1行1件のJSON）。
IMPORT_HISTORY_FILE = Path(os.getenv("IMPORT_HISTORY_FILE",
                                     str(DATA_DIR / "import_history.jsonl"))).expanduser()
# 残す件数の上限。超えたら古いものから捨てる。
IMPORT_HISTORY_MAX = int(os.getenv("IMPORT_HISTORY_MAX", "5000") or 5000)
# 画面のテーブル詳細に出すサンプル行数
IMPORT_SAMPLE_ROWS = int(os.getenv("IMPORT_SAMPLE_ROWS", "20") or 20)

# --- カタログの変更履歴 -------------------------------------------------------
# 用語集・例文を誰がいつ変えたかの記録（チャットからの登録・カタログ画面の編集の両方）。
CATALOG_HISTORY_FILE = Path(os.getenv("CATALOG_HISTORY_FILE",
                                      str(DATA_DIR / "catalog_history.jsonl"))).expanduser()
# 用語・例文の「履歴を見て戻す」の材料なので多めに残す（2026-11-03 に 2,000 → 20,000）
CATALOG_HISTORY_MAX = int(os.getenv("CATALOG_HISTORY_MAX", "20000") or 20000)

# チャットの登録カード（用語・例文）から、一般利用者もカタログを書けるようにするか。
#
# カタログは全利用者のシステムプロンプトに毎回そのまま載る。用語の定義は
# 「必ずその定義に従う」、用語のSQL式は「そのまま使う」とAIに指示しているので、
# ここを開けると、権限の低い利用者が管理者を含む全員の回答を左右できてしまう
# （書けるのは読み取り専用のSELECTだけだが、答えの中身は歪められる）。
# 既定は管理者と、管理者メニュー → 画面 の一覧にある人（下の CATALOG_CONTRIB_FILE）。
# 皆でカタログを育てる運用に戻すなら env で true にする（そのとき一覧は使わない）。
# なお、どちらの設定でも「誰がいつ何を変えたか」は catalog_history に残る。
CATALOG_OPEN_CONTRIB = (os.getenv("CATALOG_OPEN_CONTRIB", "false").strip().lower()
                        in ("1", "true", "yes", "on"))
# 管理者メニュー → 画面 で決める「カタログに登録できる人」（ログインIDの一覧）。
# 管理者はいつでも可。上の CATALOG_OPEN_CONTRIB が true なら全員可で、この一覧は使わない。
CATALOG_CONTRIB_FILE = Path(os.getenv("CATALOG_CONTRIB_FILE",
                                      str(DATA_DIR / "catalog_contrib.yaml"))).expanduser()

# --- メール送信（SMTP） -------------------------------------------------------
# ここの値は「初期値」で、画面（メール設定）から保存すると上書きされる。
#
# 社内リレー（ポート25・暗号化なし・認証なし）が前提。実運用のスクリプトが
# この型で動いているため、画面に出すのはホスト・ポート・タイムアウトだけ。
# 外部のSMTP（Gmail等）を使う環境では、暗号化と認証をここで指定する。
#   SMTP_HOST=relay.example.co.jp
#   SMTP_PORT=25
#   SMTP_SECURITY=none          # none / starttls / ssl（画面には出さない）
#   SMTP_USER=... / SMTP_PASSWORD=...   ← 認証が要るサーバのときだけ
#   SMTP_SENDER=bi-report@example.co.jp
# 画面から保存した設定の置き場。
SMTP_SETTINGS_FILE = Path(os.getenv("SMTP_SETTINGS_FILE",
                                    str(DATA_DIR / "mail_settings.yaml"))).expanduser()
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "25") or 25)
SMTP_SECURITY = (os.getenv("SMTP_SECURITY", "none").strip().lower() or "none")
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_SENDER = os.getenv("SMTP_SENDER", "").strip()
# 本文の冒頭に必ず入れる断り書き（管理者メニュー → メール設定 で変えられる。ここは初期値）。
# {app} はアプリ名に置き換わる。空にすると付けない。
MAIL_BODY_HEADER = os.getenv("MAIL_BODY_HEADER", "").strip() or (
    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    "このメールは {app} が自動で作成・送信しています。\n"
    "内容にはAIが生成した文章が含まれます。数字や結論は、必ず元のデータでお確かめください。\n"
    "このメールに返信しても、送信者には届かないことがあります。\n"
    "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
# 本文に「送信者（ログインID）」の行を入れるか
MAIL_SHOW_SENDER = (os.getenv("MAIL_SHOW_SENDER", "true").strip().lower()
                    in ("1", "true", "yes", "on"))
# 差出人の表示名。空ならアプリ名（APP_TITLE）を使う＝受け取る人に出所が分かる形にする
SMTP_SENDER_NAME = os.getenv("SMTP_SENDER_NAME", "").strip()
SMTP_TIMEOUT = int(os.getenv("SMTP_TIMEOUT", "20") or 20)
# 「メール設定」画面で宛先として登録してよいドメインの【初期値】（env では設定しない）。
# 管理者が「メール設定」画面の「登録してよいドメイン」で変更でき、画面で保存した値が
# こちらより優先される（data/mail_settings.yaml の ok_domains）。
# ここに書いたドメイン以外のアドレスは、そもそも許可リストに追加できない。
#   "@example.co.jp"    先頭の @ は付けても付けなくてもよい
#   "a.co.jp;b.co.jp"   複数なら ; か , で区切る
#   ""                  空にすると、この制限だけが外れる
#                       （宛先の許可リスト自体は必要なまま）
# 既定は空（制限なし）。本番でメールを使うときは、メール設定画面の
# 「登録してよいドメイン」で社内ドメインを設定してから宛先を登録すること。
_SEND_OK_MAIL_DOMAIN = ""
SEND_OK_MAIL_DOMAIN = [d.strip().lstrip("@").lower() for d
                       in re.split(r"[;,]", _SEND_OK_MAIL_DOMAIN)
                       if d.strip()]

# 一度に送れる宛先の上限。誤って一斉送信するのを防ぐ。
SMTP_MAX_RECIPIENTS = int(os.getenv("SMTP_MAX_RECIPIENTS", "20") or 20)
# true のあいだは実際に送らず、組み立てた内容だけ返す（既定）。
# 本番のSMTPを設定して動作を確かめてから false にすること。
SMTP_DRY_RUN = (os.getenv("SMTP_DRY_RUN", "true").strip().lower()
                in ("1", "true", "yes", "on"))

# --- OpenAI / OpenAI互換API の設定 -----------------------------------------
# OpenAI SDK は base_url の末尾に "/chat/completions" を付けて呼ぶ。
# 公式OpenAIなら base_url は .../v1。/v1 以外のパスのOpenAI互換エンドポイントを使う
# 場合は、そのパスまで（末尾の /chat/completions は付けない）で設定する。
# 管理者が「モデル設定」画面で接続先URL（チャット用・モデル一覧用のフルパス2本）を
# 保存した場合はそちらが優先され、この値は初期値になる
# （実際の参照は models.llm_chat_url / llm_models_url）。
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "").strip()
# APIキー。管理者が「モデル設定」画面で保存したキー（model_settings.yaml の api_key）が
# あればそちらが優先され、この env の値は初期値になる（実際の参照は models.llm_api_key）。
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
# 既定のモデル。ここで直接指定する（env では設定しない）。
# 使われるのは次の2通り:
#   1. 「モデル設定」画面で既定を決めていないときの、チャットの既定モデル
#   2. 裏方の処理（DBルーター・用語集やツールのAI下書き）。こちらは画面での
#      選択に関係なく常にこのモデルを使う。安く速いものを指定しておくとよい
OPENAI_MODEL = "gpt-5.6-sol"
# ※ gpt-5.6-sol は、ツールを使うとき reasoning_effort='none' が必須。gpt-6 系は 'none' を
#    断るので chat/completions ではツールが使えず、アプリは Responses API（/v1/responses）に
#    切り替えて呼ぶ。どちらも brain.py の _create が400応答から自動で学習するので、
#    ここでモデル名を変えるだけでよい（設定を書き足す必要はない）。
# 画面のプルダウンに出すモデル。空ならAPIの /models から取りに行く。
#   export OPENAI_MODELS="gpt-4o-mini;gpt-4o;5.6sol"
OPENAI_MODELS = [m.strip() for m in re.split(r"[;,]", os.getenv("OPENAI_MODELS", ""))
                 if m.strip()]
# 画像を送れるモデル（マルチモーダル）。名前の一部でよい。
#   export OPENAI_VISION_MODELS="gpt-4o;sol;vision"
OPENAI_VISION_MODELS = [m.strip().lower() for m
                        in re.split(r"[;,]", os.getenv("OPENAI_VISION_MODELS",
                                                       "gpt-4o;gpt-4.1;gpt-5;o4;sol;vision"))
                        if m.strip()]
# 利用者が選んだモデルは data/users/<ユーザー>/prefs.yaml に入る（prefs.py 参照）
# 管理者が「モデル設定」画面から保存した内容の置き場。
# 上の OPENAI_MODEL / OPENAI_MODELS / OPENAI_VISION_MODELS より優先される。
MODEL_SETTINGS_FILE = Path(os.getenv("MODEL_SETTINGS_FILE",
                                     str(DATA_DIR / "model_settings.yaml"))).expanduser()
# 画像1枚あたりの上限（MB）と、1メッセージに付けられる枚数
IMAGE_MAX_MB = float(os.getenv("IMAGE_MAX_MB", "8") or 8)
IMAGE_MAX_COUNT = int(os.getenv("IMAGE_MAX_COUNT", "4") or 4)

# 生成パラメータ（いずれも任意）。SQL生成の安定のため temperature は既定0。
# 推論を行うモデル（gpt-5.6-sol・GPT-6 系）は temperature・top_p を受け付けない。断られたら自動で外して投げ直し
# （brain._fix_for）、Responses API で呼ぶモデル（GPT-6 系）には最初から送らない。コードを直す必要はない。
OPENAI_TEMPERATURE = float(os.getenv("OPENAI_TEMPERATURE", "0") or 0)
_top_p = os.getenv("OPENAI_TOP_P")
OPENAI_TOP_P = float(_top_p) if _top_p else None
_max_tokens = os.getenv("OPENAI_MAX_TOKENS")
OPENAI_MAX_TOKENS = int(_max_tokens) if _max_tokens else None

# --- レポート（PowerPoint / Word） -------------------------------------------
# 文書に使う日本語フォント。開く側のPCに入っているものを指定すること。
# Windows なら Meiryo / 游ゴシック / MS Pゴシック あたりが確実。
REPORT_FONT_JA = os.getenv("REPORT_FONT_JA", "Meiryo").strip() or "Meiryo"
# 文書に貼るグラフ画像の大きさ（px）と倍率。倍率を上げると精細だが重くなる。
REPORT_IMAGE_WIDTH = int(os.getenv("REPORT_IMAGE_WIDTH", "1200") or 1200)
REPORT_IMAGE_HEIGHT = int(os.getenv("REPORT_IMAGE_HEIGHT", "650") or 650)
REPORT_IMAGE_SCALE = float(os.getenv("REPORT_IMAGE_SCALE", "2") or 2)

#: グラフの画像化が一度失敗したあと、これだけ時間が経ったら次の1回だけ試し直す（秒）。
#: サーバは再起動せずに何日も動くので、一時的な不調（Chrome の入れ替え中など）が
#: 直っても「画像は入れられません」のままになってしまうため、猶予を置いて試し直す。
FIGURE_RENDER_RETRY_SEC = 300
# 表紙などに入れる組織名（空なら出さない）
REPORT_ORG = os.getenv("REPORT_ORG", "").strip()

# --- 対象データの決め方 -------------------------------------------------------
# 質問ごとに、どのDBのカタログをAIに渡すか。
#   auto   … カタログ全体が「選択中モデルの上限」に収まるなら全DBを直載せ
#            （ルーター省略・選び漏れゼロ・キャッシュ最大）。超えたらルーターで
#            関係するDBだけに絞り、詳細を保ったままにする（既定）
#   router … 常にルーターで絞る（無関係なDBを本番プロンプトに一切入れない）
#   all    … 常に全DB。上限を超えると要約モード（列名が渡らない）に落ちる
SCOPE_MODE = (os.getenv("SCOPE_MODE", "auto").strip().lower() or "auto")
if SCOPE_MODE not in ("auto", "router", "all"):
    SCOPE_MODE = "auto"

# --- エージェント動作 -------------------------------------------------------
# 1質問あたり、AIが「考えてツールを呼ぶ」を何往復まで許すか。
# 1往復で複数のツールをまとめて呼べるので、実際に使えるツールの数はこれより多い。
# 暴走（同じ検索を延々と繰り返す等）を止めるための安全弁で、
# 分析→グラフ→レポートのような多段の作業では10前後が目安。
MAX_AGENT_STEPS = int(os.getenv("MAX_AGENT_STEPS", "10") or 10)
MAX_RESULT_ROWS = 2000     # 1クエリで取得・表示する最大行数
QUERY_TIMEOUT_SEC = 10     # ユーザークエリのタイムアウト(秒)
SAMPLE_ROWS_FOR_LLM = 40   # LLMへ返すサンプル行数(トークン節約)

# ファイル出力(Excel / CSV / テキスト)が1回に書き出せる最大行数。
# 画面とLLM向けの MAX_RESULT_ROWS(2,000) とは別枠。画面の表は2,000行で充分だが、
# 「CSVでください」はファイルとして全行欲しいのが普通なので、こちらの上限で取り直す。
# 既定100万行は取り込み側の上限(IMPORT_MAX_ROWS)と揃えた値。ファイルはメモリ上で
# 組み立てるので、行数×列数が大きいとその分メモリを使う。
# なお Excel のシートは仕様上 1,048,576 行までしか持てない(こちらは自動で丸める)。
EXPORT_MAX_ROWS = int(os.getenv("EXPORT_MAX_ROWS", "1000000") or 1000000)

# --- 自動プロファイリング ---------------------------------------------------
PROFILE_SAMPLE_ROWS = 5          # プロファイルに保存するサンプル行数
PROFILE_LOW_CARDINALITY = 20     # 実値一覧を保持する distinct 数の上限
PROFILE_TIMEOUT_SEC = 30         # プロファイリング中の1クエリのタイムアウト(秒)
PROFILE_STATS_MAX_ROWS = 2_000_000  # これ以上の行数のテーブルは列統計をスキップ
# ER図で線を結んだときの実データ検査。50万行級の表でも数秒で返すため、
# 一致率・参照率は「値の種類」の標本で見積もり、1本のクエリに上限（秒）を掛ける。
# 間に合わなければ「確認しきれなかった」と返して人が決める（env では変えず、ここで決める）
# SQLite の書き込み方式を WAL（Write-Ahead Log）にするか。
# True だと、取り込み（長い書き込み）の最中でも利用者の問い合わせが待たされない。
#   実測（100万セル級の書き込みを6秒つかんだとき、本番と同じ読み方で）:
#     既定の方式 … 問い合わせが 6.06 秒待たされる（30秒を超えると database is locked）
#     WAL        … 0.02 秒。待たされない
# 横に 統合.db-wal / 統合.db-shm という作業ファイルができる。**DBを手でコピーして
# 控えを取るときは、この2つも一緒にコピーする**（.db だけでは直前の取り込みが欠ける）。
# ネットワーク共有フォルダに DATA_DIR を置くと WAL は使えない（SQLite の制約）。
# その構成では False にする。起動時に切り替えられなければ、そのまま既定の方式で動く。
SQLITE_WAL = True

LINK_CHECK_TIMEOUT_SEC = 5          # 1本のクエリの上限（秒）
LINK_CHECK_SAMPLE_ROWS = 2000       # 見積もりに使う「値の種類」の標本数（相手の表は1回読むだけ）
# ER図の「結合を探す」。全表の全列を実データで調べた候補の保存先と、親側の標本数
# （子の標本 LINK_CHECK_SAMPLE_ROWS と親の標本の重なりで組を絞るので、親は多めに持つ）
JOIN_CANDIDATES_FILE = DATA_DIR / "join_candidates.json"
JOIN_PARENT_SAMPLE_ROWS = 20000

# --- プロンプト組み立て -----------------------------------------------------
# 選択スコープのカタログ全文がこの文字数以下なら、すべて system prompt にインライン。
# 超える場合はテーブル一覧などの要約のみ入れ、詳細は describe_table ツールで取得させる。
#
# 既定の80,000字は実測に基づく。全DB選択（11DB・58,000字）で gpt-4o-mini に渡すと
# 入力52,000トークン・初回3秒、2回目以降はプロンプトキャッシュがほぼ全体に効いて
# 1.7秒・費用は1問1円未満だった。システムプロンプトは「全員に共通の決めごと → 道具の一覧 →
# SQLルール → カタログ → 利用者ごと・時間で変わる部分（不調データの注記・文書の一覧・
# パーソナライズ・現在時刻）」の順に組む（brain.build_system_prompt）ので、カタログの内容を
# 変えない限りそこまでは毎回同一で、キャッシュに乗る。効き具合はサーバのログの [turn] 行
# （入力トークン数と、うちキャッシュが効いた数）で確かめられる。
# 逆に、要約に落ちると列名がAIに渡らず「その列は無い」と誤答する原因になる。
# 上限は「渡らない」を防ぐためではなく、モデルのコンテキストを守るための安全弁。
#
# ここは初期値で、「モデル設定」画面で決めた値があればそちらが優先される
# （models.prompt_inline_limit() を参照）。
# ※ 現在は「選択中モデルの文脈量」から自動で決めるため、この値は使っていない。
#   古い env との互換のために読むだけ（models.inline_limit_for を参照）。
PROMPT_INLINE_LIMIT_CHARS = int(os.getenv("PROMPT_INLINE_LIMIT_CHARS", "80000") or 80000)

# モデルが一度に読める量（トークン）。OpenAI公式リファレンス（developers.openai.com/api/docs/models）
# の Context window の値。名前の部分一致で当てる（長い名前から見る）ので、
# "gpt-4o-mini-2024-07-18" のような日付つきスナップショットも "gpt-4o-mini" に当たる。
#
# ここに無いモデル（ゲートウェイ独自の名前や他社モデル）は MODEL_CONTEXT_DEFAULT を仮の値に
# 使い、画面に「推定」と出す。正しい値は「モデル設定」画面で管理者が登録できる
# （models.py の context_overrides）。ここは既定値であって上書きの土台。
MODEL_CONTEXT_WINDOWS = {
    # GPT-5.6（2026）
    "gpt-5.6": 1_050_000,
    # GPT-5 系（2025-08）: 400K。mini / nano も同じ
    "gpt-5-mini": 400_000,
    "gpt-5-nano": 400_000,
    "gpt-5": 400_000,
    # GPT-4.1 系（2025-04）: 1,047,576。mini / nano も同じ
    "gpt-4.1-mini": 1_047_576,
    "gpt-4.1-nano": 1_047_576,
    "gpt-4.1": 1_047_576,
    # GPT-4o 系: 128K
    "gpt-4o-mini": 128_000,
    "gpt-4o": 128_000,
    "chatgpt-4o": 128_000,
    # o シリーズ（推論）: 200K
    "o4-mini": 200_000,
    "o4": 200_000,
    "o3-mini": 200_000,
    "o3": 200_000,
    "o1-mini": 128_000,
    "o1": 200_000,
    # 旧世代
    "gpt-4-turbo": 128_000,
    "gpt-4-32k": 32_768,
    "gpt-4": 8_192,
    "gpt-3.5-turbo-16k": 16_385,
    "gpt-3.5-turbo": 16_385,
}
MODEL_CONTEXT_DEFAULT = int(os.getenv("MODEL_CONTEXT_DEFAULT", "128000") or 128000)

# --- レート制限（429）への対応 -------------------------------------------------
# OpenAI は短時間に問い合わせが集中すると 429 を返す。多くは数秒待てば通る。
#
# SDK自体も2回までは自動で投げ直すが、それでも足りないことがある。
# 足りなかったときにその場で終わらせず、アプリ側でも待って投げ直す。
# エラー文の「Please try again in 300ms」や retry-after ヘッダに従うので、
# 実際の待ちはたいてい1秒未満で済む。
#
# 0 にするとこの再試行を行わない（SDKの2回だけになる）。
LLM_RATE_LIMIT_RETRIES = int(os.getenv("LLM_RATE_LIMIT_RETRIES", "3") or 3)
# 1回あたりの待ち時間の上限（秒）。サーバが「60秒待て」と言ってきても、
# 利用者を待たせすぎないためここで頭打ちにする。
LLM_RATE_LIMIT_MAX_WAIT = float(os.getenv("LLM_RATE_LIMIT_MAX_WAIT", "20") or 20)
# 同時に「待ち」に入れる本数の上限。サーバのスレッドは THREADS 本（32）しかないので、
# 全員が待つとページの表示も含めて全部詰まる。これを超えた質問は待たずに
# 「混み合っています」で返す（利用者は少しおいてから送り直せる）。
LLM_RATE_LIMIT_MAX_WAITERS = 8

# --- ナレッジベース（LightRAG連携） -------------------------------------------
# 社内文書の検索は、別に立てた LightRAG サーバへHTTPで問い合わせる。
# このアプリは索引を持たない（索引作成は重く、GPUのある別サーバで動かすため）。
#
# 接続先は env でもコードでもなく「ナレッジベース」画面から登録する。
# IT部門から払い出されるのが URL と APIキー の2つだけ、という前提のため。
# 登録が1件も無ければ、AIにナレッジ検索ツールを渡さない（他の機能はそのまま動く）。
KNOWLEDGE_BASES_FILE = Path(os.getenv("KNOWLEDGE_BASES_FILE",
                                      str(DATA_DIR / "knowledge_bases.json"))).expanduser()

# 各ナレッジベースへの検索タイムアウト（秒）。
# 文書の取り込み中は LightRAG 側が抽出処理で埋まり、検索の応答が遅くなる。
# 短すぎると取り込み中は毎回タイムアウトするので余裕を持たせている。
RAG_RETRIEVE_TIMEOUT = int(os.getenv("RAG_RETRIEVE_TIMEOUT", "180") or 180)
# 複数のナレッジベースへ同時に投げる数。登録が増えても待ち時間が伸びないようにする。
RAG_FANOUT_WORKERS = int(os.getenv("RAG_FANOUT_WORKERS", "8") or 8)

# --- 検索の効き方の初期値 ---
# 利用者はチャット画面のサイドバーから個別に変えられる（rag/settings.py）。
# ここの値は「初期値に戻す」の戻り先になるので、全体の既定を変えたいときはここを直す。
# 明示的に設定を変えていない利用者は、ここを変えれば新しい既定に追随する。
RAG_RETRIEVE_MODE = os.getenv("RAG_RETRIEVE_MODE", "mix").strip() or "mix"
# 1つのナレッジベースから取る文章の数
RAG_CHUNK_TOP_K = int(os.getenv("RAG_CHUNK_TOP_K", "10") or 10)
# ナレッジグラフから取るエンティティ／関係の数
RAG_TOP_K = int(os.getenv("RAG_TOP_K", "40") or 40)
# 統合後、AIに渡す参考情報の最大文字数。
# ツール1回ぶんの戻り値なので、モデルの文脈量に対して控えめにしておく
# （1つの質問でナレッジ検索を何度も呼ぶことがあり、そのたびに積み上がるため）。
RAG_MAX_CONTEXT_CHARS = int(os.getenv("RAG_MAX_CONTEXT_CHARS", "12000") or 12000)

# --- 認証 -------------------------------------------------------------------
# ログイン関係の設定（認証方式・常設管理者・認証APIの項目名）は、env でも
# ここでもなく **auth.py の冒頭にすべて集約** してある。LDAP切替や管理者
# パスワードの変更は auth.py を編集する（触るファイルを1つに閉じるため）。

# ユーザーごとのカタログ／チャット履歴の置き場所（data/users/<ユーザー名>/）
USER_META_DIR = DATA_DIR / "users"

# --- チャット履歴 -----------------------------------------------------------
# 1人あたり保持する会話の本数。超えた分は古い順に自動削除する。
CHAT_HISTORY_LIMIT = 100
# 保存期間（日）。最後に使った日からこれを過ぎた会話は自動削除する。
# 既定は3か月。0 にすると期限で消さない（本数の上限だけが効く）。
# env に空で書かれていたとき（CHAT_HISTORY_DAYS= のような書き方）は、
# 「期限なし」ではなく既定の90日に戻す（空欄は「指定していない」の意味なので）
CHAT_HISTORY_DAYS = int(os.getenv("CHAT_HISTORY_DAYS", "").strip() or "90")
# 作成したファイル(Excel/CSV等)を履歴に埋め込む上限。超えるものは本体を保存せず、
# 過去の会話を開いたときは「再ダウンロードできない」旨だけ表示する。
CHAT_EMBED_FILE_MAX_BYTES = 2 * 1024 * 1024

# LLMへ渡す会話履歴の上限。長い会話で文脈を食い潰さないための2つの目盛り。
#   CHAT_KEEP_IMAGE_TURNS … 画像を残す「直近の質問の数」。
#     画像はその質問のためのもので、base64は1枚で数MBになる。ここを超えた
#     古い質問の画像は、短い注記に差し替えて履歴から外す（画面には残る）。
#   CHAT_ANSWER_RESERVE_TOKENS … 回答とツール結果のために空けておく枠。
#     モデルの文脈から、システムプロンプト・ツール定義・この枠を引いた
#     残りが履歴に使える量になる。足りなくなったら古い質問から落とす。
CHAT_KEEP_IMAGE_TURNS = int(os.getenv("CHAT_KEEP_IMAGE_TURNS", "2") or 2)
CHAT_ANSWER_RESERVE_TOKENS = int(os.getenv("CHAT_ANSWER_RESERVE_TOKENS", "6000") or 6000)
# 直近この数の質問は、上限を超えていても必ず残す（会話が成り立たなくなるため）
CHAT_KEEP_TURNS_MIN = int(os.getenv("CHAT_KEEP_TURNS_MIN", "2") or 2)

#: 同じ会話への送信が重なったとき、順番待ちする上限（秒）。
#: 会話の保存は「読む → 足す → まるごと書き戻す」形なので、重なると
#: 片方のやり取りが消える。ここで待たせて直列にする。
#: 待ちきれないときは止めずに進む（鍵が返らなくなった会話を使えなくしないため）。
CHAT_LOCK_WAIT_SEC = int(os.getenv("CHAT_LOCK_WAIT_SEC", "120") or 120)

# --- ファイル出力 -----------------------------------------------------------
# True にすると、ファイル作成後にボタンを押さなくてもブラウザの保存が始まる
# （Excel / CSV / テキスト / ZIP 共通）。ブラウザ側の設定（自動ダウンロードの
# ブロック等）で止められることがあるため、退避用のダウンロードボタンは
# 折りたたんで残す。
AUTO_DOWNLOAD = True

# --- アプリ表示 -------------------------------------------------------------
# ナレッジ検索（LightRAG）・マイエージェント（AIとの対話）・マイロボット（保存した
# 手順の自動実行）をひとつに束ねた名前。ログイン画面と各画面のタブ名に出る。
APP_TITLE = os.getenv("APP_TITLE", "").strip() or "AIワークハブ"
# ログイン画面で名前の下に出す一言（3つの柱）。env の APP_TAGLINE で差し替えられる
APP_TAGLINE = os.getenv("APP_TAGLINE", "").strip() or "ナレッジ検索 × マイエージェント × マイロボット"

# チャット入力欄のプレースホルダ
# 画像を扱えるモデルのときは、貼り付け・ドロップの案内を chat.js が末尾に足す
APP_INPUT_PLACEHOLDER = "データについて質問してください…"

# 起動時にデータ用フォルダを用意
DATA_DIR.mkdir(parents=True, exist_ok=True)


# --- 設定ファイルの書き込み（途中の状態を残さない） --------------------------------
# カタログ・利用者の好み・取り込みの予定・マイロボット・各種設定は、どれも
# 「読む → 直す → 丸ごと書き直す」形です。直接上書きすると、書いている途中で落ちた
# （停電・強制終了・ディスク満杯）ときに途中までのファイルが残り、次に読んだ側が
# 「空」や「壊れている」と見なします（カタログが壊れると、利用者には空のカタログが見え、
# 管理者の保存は以後ずっと断られます）。書き込みはすべてここを通します。

def replace_atomic(tmp, target) -> None:
    """一時ファイルを本体に置き換える（置き換えは一瞬で、途中の状態が無い）。

    Windows では、別のプログラム（エディタ・ウイルス対策・読み取り中の別スレッド）が
    開いている瞬間に PermissionError になることがあるので、少し待って数回やり直す。
    それでも駄目なら一時ファイルを片付けてから例外をそのまま上げる（黙って捨てない）。
    """
    import os as _os
    import time as _time
    tmp, target = Path(tmp), Path(target)
    for i in range(5):
        try:
            _os.replace(tmp, target)
            return
        except PermissionError:
            if i == 4:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            _time.sleep(0.05 * (i + 1))


def write_text_atomic(target, text: str) -> None:
    """設定・カタログのファイルを、一時ファイル経由で書く。"""
    import os as _os
    import threading as _threading
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{_os.getpid()}.{_threading.get_ident()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    replace_atomic(tmp, target)
