"""読み上げ用テキストの整形（I/O を行わない純粋関数のみ）。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from unicodedata import east_asian_width

# id -> 表示名。見つからなければ None を返す。
NameResolver = Callable[[int], "str | None"]


@dataclass(frozen=True)
class WordDictionary:
    """コンパイル済みのサーバー辞書。"""

    words: Mapping[str, str] = field(default_factory=dict)
    pattern: re.Pattern[str] | None = None

    def apply(self, text: str, limit: int | None = None) -> str:
        """辞書の単語を読みに置き換える。``limit`` を指定すると、結果がその文字数に達した時点で打ち切る。"""
        if self.pattern is None:
            return text
        if limit is None:
            return self.pattern.sub(lambda m: self.words[m.group(0)], text)
        # 短い単語を長い読みにする登録があっても、置換後の文字列が際限なく長くならないようにする
        parts: list[str] = []
        size = 0
        position = 0
        for match in self.pattern.finditer(text):
            piece = text[position : match.start()] + self.words[match.group(0)]
            parts.append(piece)
            size += len(piece)
            position = match.end()
            if size >= limit:
                return "".join(parts)[:limit]
        parts.append(text[position:])
        return "".join(parts)[:limit]


EMPTY_DICTIONARY = WordDictionary()


def compile_dictionary(words: Mapping[str, str]) -> WordDictionary:
    """単語→読みの辞書から置換用の正規表現を作る。長い単語を優先してマッチさせる。

    空や空白だけの単語は無視する（空の単語は文字と文字のあいだのすべてにマッチしてしまうため）。
    """
    words = {word: reading for word, reading in words.items() if word.strip()}
    if not words:
        return EMPTY_DICTIONARY
    pattern = re.compile("|".join(re.escape(k) for k in sorted(words, key=len, reverse=True)))
    return WordDictionary(words, pattern)


# --- 置換規則 ---
# ```コードブロック```（言語指定付きも含む）。閉じていない ``` は対象外
_CODE_BLOCK_RE = re.compile(r"```.*?```", flags=re.DOTALL)
# `インラインコード` / ``インラインコード``
_INLINE_CODE_RE = re.compile(r"(?<!`)(`{1,2})(?!`)([^\n]+?)(?<!`)\1(?!`)")
_URL_RE = re.compile(r"https?://\S+")
_SPOILER_RE = re.compile(r"\|\|.*?\|\|", flags=re.DOTALL)
_USER_MENTION_RE = re.compile(r"<@!?([0-9]+)>")
_ROLE_MENTION_RE = re.compile(r"<@&([0-9]+)>")
_CHANNEL_MENTION_RE = re.compile(r"<#([0-9]+)>")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:(\w+):[0-9]+>")
# タイムスタンプ <t:1700000000> / <t:1700000000:R>（表示形式 t T d D f F R）
_TIMESTAMP_RE = re.compile(r"<t:-?[0-9]+(?::[tTdDfFR])?>")
# スラッシュコマンドのメンション </help:123> / </dict list:123>（サブコマンドは空白区切りで2段まで）
_COMMAND_MENTION_RE = re.compile(r"</([-\w]+(?: [-\w]+){0,2}):[0-9]+>")
# Unicode の絵文字（😀 👍🏻 ❤️ 🇯🇵 👨‍👩‍👧 など）。VOICEVOX は読まないため、読み上げる前に取り除く
_EMOJI_RE = re.compile(
    # 絵文字・記号の面（顔・動物・乗り物・国旗の地域指示文字・肌の色の修飾子などを含む U+1F000〜U+1FAFF）
    "[\U0001f000-\U0001faff]"
    # 記号のうち、絵文字の異体字セレクタ（U+FE0F）が付いたもの（❤️ ☀️ など。★ や ♪ だけなら残す）
    "|[\u2190-\u2bff\u3030\u303d\u3297\u3299]\ufe0f"
    # 記号のうち、既定で絵文字として表示されるもの（⌚ ☕ ♈ ⚡ ⛔ ✅ ✨ ❌ ❓ ❗ ➕ ⬛ ⭐ ⭕ など）
    "|[\u231a\u231b\u23e9-\u23ec\u23f0\u23f3\u25fd\u25fe\u2614\u2615\u2648-\u2653\u267f\u2693\u26a1"
    "\u26aa\u26ab\u26bd\u26be\u26c4\u26c5\u26ce\u26d4\u26ea\u26f2\u26f3\u26f5\u26fa\u26fd\u2705"
    "\u270a\u270b\u2728\u274c\u274e\u2753-\u2755\u2757\u2795-\u2797\u27b0\u27bf\u2b1b\u2b1c\u2b50\u2b55]"
    # ゼロ幅接合子（ZWJ）・異体字セレクタ・キーキャップ（1️⃣ は「1」が残る）・タグ文字（地域の旗）
    "|[\u200d\ufe0e\ufe0f\u20e3\U000e0020-\U000e007f]"
)
# *斜体* / **太字** / ***太字斜体***: 記号の内側が空白で始まる・終わる場合（例: `2 * 3 * 4`）は対象外
_ASTERISK_RE = re.compile(r"(?<!\*)(\*{1,3})(?=\S)(.+?)(?<=\S)\1(?!\*)")
# _斜体_ / __下線__: Discord と同様、英数字に挟まれた `_`（例: snake_case_name）は対象外
_UNDERSCORE_RE = re.compile(r"(?<![A-Za-z0-9_])(_{1,2})([^_\n]+?)\1(?![A-Za-z0-9_])")


CODE_BLOCK_TEXT = "コード省略"
SPOILER_TEXT = "ネタバレ"
URL_TEXT = "URL"
TIMESTAMP_TEXT = "時刻"
# コードブロックの中身を読むときに外す、最初の行の言語指定（```py など）
_CODE_BLOCK_CONTENT_RE = re.compile(r"```(?:[A-Za-z0-9_+#.-]*\n)?(.*?)```", flags=re.DOTALL)
_SPOILER_CONTENT_RE = re.compile(r"\|\|(.*?)\|\|", flags=re.DOTALL)


@dataclass(frozen=True)
class ReadOptions:
    """サーバーごとの読み上げの切り替え（y.read）。既定は従来どおりの読み方。"""

    # True: URL を「URL」と読む / False: 読まない
    url: bool = True
    # True: サーバー絵文字の名前を読む / False: 読まない
    emoji: bool = True
    # True: コードブロックの中身を読む / False: 「コード省略」と読む
    code: bool = False
    # True: ネタバレ（||...||）の中身を読む / False: 「ネタバレ」と読む
    spoiler: bool = False


DEFAULT_READ_OPTIONS = ReadOptions()
TRUNCATED_SUFFIX = " 以下略"
# 辞書を当てる前の本文の上限（Discord のメッセージの上限）と、辞書を当てたあとの上限。
# 最終的な長さは MAX_READ_LENGTH（build_read_text の max_length）で切り詰める
MAX_INPUT_LENGTH = 4000
MAX_EXPANDED_LENGTH = 20000

# メンション・サーバー絵文字・タイムスタンプ・スラッシュコマンドのメンション
# （辞書を当てるあいだ、記号1文字に置き換えて守る）
_PROTECTED_RE = re.compile(
    r"<@[!&]?[0-9]+>|<#[0-9]+>|<a?:\w+:[0-9]+>|<t:-?[0-9]+(?::[tTdDfFR])?>|</[-\w]+(?: [-\w]+){0,2}:[0-9]+>"
)
# 守った部分の目印に使う私用領域の文字（補助私用面 A。本文の上限より十分多い）
_PLACEHOLDER_BASE = 0xF0000
_PLACEHOLDER_RE = re.compile("[\U000f0000-\U000ffffd]")


def _protect(text: str) -> tuple[str, list[str]]:
    """メンション・サーバー絵文字などを目印の1文字に置き換える（``<@123>`` の数字などが辞書で壊れないように）。"""
    tokens: list[str] = []

    def keep(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return chr(_PLACEHOLDER_BASE + len(tokens) - 1)

    return _PROTECTED_RE.sub(keep, text), tokens


def _restore(text: str, tokens: Sequence[str]) -> str:
    if not tokens:
        return text

    def put_back(match: re.Match[str]) -> str:
        index = ord(match.group(0)) - _PLACEHOLDER_BASE
        return tokens[index] if index < len(tokens) else match.group(0)

    return _PLACEHOLDER_RE.sub(put_back, text)


def replace_code(text: str, read: bool = False) -> str:
    """コードブロックは「コード省略」に（``read=True`` なら言語指定を除いた中身に）する。

    インラインコードは中身だけにする。
    """
    if read:
        text = _CODE_BLOCK_CONTENT_RE.sub(lambda m: m.group(1).strip(), text)
    else:
        text = _CODE_BLOCK_RE.sub(CODE_BLOCK_TEXT, text)
    text = _INLINE_CODE_RE.sub(r"\2", text)
    return text


def truncate(text: str, max_length: int) -> str:
    """``max_length`` 文字を超えたら切り詰めて「以下略」を付ける。0 以下なら無制限。"""
    if max_length <= 0 or len(text) <= max_length:
        return text
    return text[:max_length].rstrip() + TRUNCATED_SUFFIX


def replace_urls(text: str, read: bool = True) -> str:
    """URL を「URL」に置き換える（``read=False`` なら消す）。"""
    return _URL_RE.sub(URL_TEXT if read else "", text)


def replace_spoilers(text: str, read: bool = False) -> str:
    """ネタバレ（||...||）を「ネタバレ」に置き換える（``read=True`` なら中身だけにする）。"""
    if read:
        return _SPOILER_CONTENT_RE.sub(r"\1", text)
    return _SPOILER_RE.sub(SPOILER_TEXT, text)


def replace_mentions(
    text: str,
    *,
    user_name: NameResolver | None = None,
    role_name: NameResolver | None = None,
    channel_name: NameResolver | None = None,
) -> str:
    def resolve(resolver: NameResolver | None, raw_id: str) -> str | None:
        return resolver(int(raw_id)) if resolver is not None else None

    text = _USER_MENTION_RE.sub(lambda m: "アット" + (resolve(user_name, m.group(1)) or "不明なユーザー"), text)
    text = _ROLE_MENTION_RE.sub(lambda m: "アット" + (resolve(role_name, m.group(1)) or "不明なロール"), text)
    text = _CHANNEL_MENTION_RE.sub(lambda m: resolve(channel_name, m.group(1)) or "不明なチャンネル", text)
    return text


def replace_custom_emojis(text: str, read: bool = True) -> str:
    """サーバー絵文字（アニメーション絵文字 <a:name:id> も含む）を名前に置換する（``read=False`` なら消す）。"""
    return _CUSTOM_EMOJI_RE.sub(r"\1" if read else "", text)


def replace_timestamps(text: str) -> str:
    """タイムスタンプ（<t:1700000000:R> など）を「時刻」に置き換える（数字を読み上げないように）。"""
    return _TIMESTAMP_RE.sub(TIMESTAMP_TEXT, text)


def replace_command_mentions(text: str) -> str:
    """スラッシュコマンドのメンション（</help:123> など）をコマンド名（help）に置き換える。"""
    return _COMMAND_MENTION_RE.sub(r"\1", text)


def strip_emojis(text: str) -> str:
    """Unicode の絵文字（肌の色・異体字セレクタ・ZWJ でつないだ組み合わせも含む）を取り除く。"""
    return _EMOJI_RE.sub("", text)


def strip_markdown(text: str) -> str:
    text = _ASTERISK_RE.sub(r"\2", text)
    text = _UNDERSCORE_RE.sub(r"\2", text)
    return text


def build_read_text(
    text: str,
    dictionary: WordDictionary | None = None,
    *,
    user_dictionary: WordDictionary | None = None,
    user_name: NameResolver | None = None,
    role_name: NameResolver | None = None,
    channel_name: NameResolver | None = None,
    max_length: int = 0,
    attachments: str = "",
    options: ReadOptions = DEFAULT_READ_OPTIONS,
) -> str:
    """メッセージ本文を読み上げ用に整形する。

    処理順: コード → 辞書置換（個人辞書 ``user_dictionary`` → サーバー辞書）→ URL → ネタバレ → メンション
    → タイムスタンプ → スラッシュコマンドのメンション → サーバー絵文字 → Unicode の絵文字 → マークダウン
    → 添付ファイルの説明（``attachments``、:func:`describe_attachments` の結果）を末尾に追加 → 文字数制限。
    コードを最初に処理するのは、コード内の文字列が辞書や URL として読まれないようにするため。
    辞書置換のあいだ、メンション・サーバー絵文字・タイムスタンプ・スラッシュコマンドのメンション
    （``<@123>`` など）は辞書で壊れないように守っておく。
    Unicode の絵文字は辞書のあとに取り除く（辞書に絵文字の読みを登録していればそちらが使われる）。
    辞書置換の前の本文は ``MAX_INPUT_LENGTH``、置換後は ``MAX_EXPANDED_LENGTH`` 文字で打ち切る。
    ``max_length`` が正なら、添付ファイルの説明も含めた整形後の文字数で切り詰める（0 以下で無制限）。
    ``options`` でサーバーごとの URL・サーバー絵文字・コードブロック・ネタバレの読み方を切り替える。
    """
    text = replace_code(text[:MAX_INPUT_LENGTH], read=options.code)
    if dictionary is not None or user_dictionary is not None:
        text, protected = _protect(text)
        # 個人辞書（発言者の辞書）を先に、サーバー辞書をあとに当てる
        for words in (user_dictionary, dictionary):
            if words is not None:
                text = words.apply(text, limit=MAX_EXPANDED_LENGTH)
        text = _restore(text, protected)
    text = replace_urls(text, read=options.url)
    text = replace_spoilers(text, read=options.spoiler)
    text = replace_mentions(text, user_name=user_name, role_name=role_name, channel_name=channel_name)
    text = replace_timestamps(text)
    text = replace_command_mentions(text)
    text = replace_custom_emojis(text, read=options.emoji)
    text = strip_emojis(text)
    text = strip_markdown(text)
    if attachments:
        text = f"{text} {attachments}" if text.strip() else attachments
    return truncate(text, max_length)


# --- 添付ファイル・スタンプ ---
# (種類, 2つ以上のときの助数詞)。読み上げる順番もこの順
_ATTACHMENT_KINDS = {
    "image": ("画像", "枚"),
    "video": ("動画", "本"),
    "audio": ("音声", "件"),
    "file": ("ファイル", "件"),
}
_EXTENSION_KINDS = {
    **dict.fromkeys(("png", "jpg", "jpeg", "gif", "webp", "bmp", "avif", "heic"), "image"),
    **dict.fromkeys(("mp4", "mov", "webm", "mkv", "avi"), "video"),
    **dict.fromkeys(("mp3", "wav", "ogg", "m4a", "flac", "aac", "opus"), "audio"),
}


def attachment_kind(content_type: str | None, filename: str = "") -> str:
    """``image`` / ``video`` / ``audio`` / ``file`` のいずれか。content_type が無ければ拡張子で判断する。"""
    if content_type:
        major = content_type.split("/", 1)[0].strip().lower()
        return major if major in ("image", "video", "audio") else "file"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return _EXTENSION_KINDS.get(extension, "file")


def describe_attachments(
    attachments: Sequence[tuple[str | None, str]] = (),
    sticker_names: Sequence[str] = (),
) -> str:
    """添付ファイル（(content_type, ファイル名) の列）とスタンプ名から読み上げ用の説明を作る。

    例: 画像1つ → 「画像」、画像2つと動画1つ → 「画像2枚 動画」、スタンプ → 「スタンプ 名前」。
    """
    counts: dict[str, int] = {}
    for content_type, filename in attachments:
        kind = attachment_kind(content_type, filename)
        counts[kind] = counts.get(kind, 0) + 1
    parts = []
    for kind, (label, counter) in _ATTACHMENT_KINDS.items():
        count = counts.get(kind, 0)
        if count == 1:
            parts.append(label)
        elif count > 1:
            parts.append(f"{label}{count}{counter}")
    parts += [f"スタンプ {name}" for name in sticker_names]
    return " ".join(parts)


# --- 合成用の分割 ---
# 文の終わり。この直後（続く記号・閉じ括弧を含めて）で必ず区切る
SENTENCE_ENDS = frozenset("。！？!?")
# 読点。長すぎる場合だけここで区切る
COMMAS = frozenset("、，")
# 区切りの直後にあっても前のかたまりに含める記号（「！？」「…」の連続や閉じ括弧を分断しない）
_CLOSING_BRACKETS = frozenset("」』）)】〕］]〉》”’")
_TRAILING = SENTENCE_ENDS | COMMAS | _CLOSING_BRACKETS | frozenset("…‥・ー〜～\"'")
DEFAULT_SOFT_LIMIT = 40


def _consume_trailing(text: str, i: int) -> int:
    """``text[i]`` 以降の記号・閉じ括弧の続きを読み飛ばした位置を返す。"""
    while i < len(text) and text[i] in _TRAILING:
        i += 1
    return i


def _is_punctuation_only(text: str) -> bool:
    return all(unicodedata.category(ch)[0] in "PSZ" for ch in text)


# 文字（L）・数字（N）だが、それだけでは Open JTalk が読めない文字（音素が1つもないと合成が失敗する）。
# 長音記号・踊り字・一部の小書き仮名など（voicevox_core 0.16.4 で「ー」「々」「ゎ」「ヵ」だけの文の失敗を確認）
_SILENT_CHARS = frozenset("ーｰ々〃〻ゝゞヽヾ〆ゎゕゖヮヵヶヷヸヹヺﾞﾟ") | frozenset(map(chr, range(0x31F0, 0x3200)))


def has_readable(text: str) -> bool:
    """読める文字（記号・空白・長音記号・踊り字などを除いた文字か数字）を含むか。

    含まないテキスト（「ー」「？」「…」「^^」だけなど）を合成すると、Open JTalk が解釈できずに失敗する。
    """
    return any(unicodedata.category(ch)[0] in "LN" and ch not in _SILENT_CHARS for ch in text)


def _split_sentences(line: str) -> list[str]:
    pieces = []
    start = i = 0
    while i < len(line):
        if line[i] in SENTENCE_ENDS:
            end = _consume_trailing(line, i + 1)
            # 「すごい！」と言った。のように、閉じ括弧の直後に同じ行の続きがあれば文の途中なので区切らない
            if any(ch in _CLOSING_BRACKETS for ch in line[i + 1 : end]) and end < len(line) and not line[end].isspace():
                i = end
                continue
            i = end
            pieces.append(line[start:i])
            start = i
        else:
            i += 1
    pieces.append(line[start:])
    return pieces


def _split_long(sentence: str, soft_limit: int) -> list[str]:
    """``soft_limit`` 文字を超える文を読点で分ける。読点がなければそのまま。"""
    pieces = []
    rest = sentence
    while len(rest) > soft_limit:
        # 読点の直後（続く記号を含む）の位置の候補。先頭の読点（中身のないかたまり）は使わない
        cuts = []
        for i, ch in enumerate(rest):
            if ch in COMMAS:
                end = _consume_trailing(rest, i + 1)
                if not _is_punctuation_only(rest[:end]) and end < len(rest):
                    cuts.append(end)
        if not cuts:
            break
        before = [c for c in cuts if c <= soft_limit]
        cut = before[-1] if before else cuts[0]
        pieces.append(rest[:cut])
        rest = rest[cut:]
    pieces.append(rest)
    return pieces


def split_for_synthesis(text: str, soft_limit: int = DEFAULT_SOFT_LIMIT) -> list[str]:
    """読み上げテキストを、合成・再生を早く始めるためのかたまりに分ける。

    * 「。！？!?」の後（続く「！？」「…」や閉じ括弧も前に含める）と改行で区切る。ただし閉じ括弧の直後に
      同じ行の続きがある場合（「すごい！」と言った。）は文の途中なので区切らない。
    * 読点「、，」では、かたまりが ``soft_limit`` 文字を超えるときだけ区切る（上限より前の最後の読点、
      なければ上限より後の最初の読点）。読点ごとに区切るとそのたびにイントネーションがリセットされ、
      不自然な読み方になるため。
    * 句読点のない長い文は途中で切らない。空白だけのかたまりは捨て、読める文字のないかたまり
      （記号・長音記号だけなど。:func:`has_readable`）は前に連結する。
    * 全体に読める文字がなければ空のリストを返す（Open JTalk が解釈できず合成に失敗するため）。
    """
    chunks: list[str] = []
    for line in text.splitlines():
        for sentence in _split_sentences(line):
            for piece in _split_long(sentence, soft_limit):
                piece = piece.strip()
                if not piece:
                    continue
                if chunks and not has_readable(piece):
                    chunks[-1] += piece
                elif len(chunks) == 1 and not has_readable(chunks[0]):
                    chunks[0] += piece  # 先頭に読める文字がなかった場合は次に連結する
                else:
                    chunks.append(piece)
    if len(chunks) == 1 and not has_readable(chunks[0]):
        return []
    return chunks


# --- 入退室 ---
JOIN = "join"
LEAVE = "leave"


def voice_transition(
    before_channel_id: int | None,
    after_channel_id: int | None,
    bot_channel_id: int | None,
    *,
    is_bot: bool,
) -> str | None:
    """Bot のいるボイスチャンネルへの入室なら ``JOIN``、退室なら ``LEAVE``、それ以外は None。

    チャンネル間の移動は、Bot のいるチャンネルから出れば退室、入れば入室として扱う。
    ミュート・配信など、チャンネルが変わらない更新は None。Bot（他の Bot を含む）は対象外。
    """
    if is_bot or bot_channel_id is None or before_channel_id == after_channel_id:
        return None
    if after_channel_id == bot_channel_id:
        return JOIN
    if before_channel_id == bot_channel_id:
        return LEAVE
    return None


def announce_text(kind: str, display_name: str) -> str:
    return f"{display_name}さんが{'入室' if kind == JOIN else '退室'}しました"


# 同じ人が続けて発言した場合、この秒数以内なら名前を読み上げない
NAME_SKIP_SECONDS = 30.0


def should_read_name(
    previous: tuple[int, float] | None, user_id: int, now: float, window: float = NAME_SKIP_SECONDS
) -> bool:
    """名前を読み上げるか。``previous`` はそのサーバーで直前に読み上げた発言の (ユーザーID, 時刻)。

    同じ人の発言が ``window`` 秒以内に続いた場合は読み上げない（連投のたびに名前を読まない）。
    """
    if previous is None:
        return True
    last_user, last_time = previous
    return last_user != user_id or now - last_time > window


# 自動切断のあと、この秒数のあいだは自動接続しない（接続と切断を繰り返さないように）
AUTOJOIN_COOLDOWN = 30.0


def autojoin_allowed(last_auto_disconnect: float | None, now: float, cooldown: float = AUTOJOIN_COOLDOWN) -> bool:
    """自動切断から ``cooldown`` 秒以上たっていれば（または一度も自動切断していなければ）自動接続してよい。"""
    return last_auto_disconnect is None or now - last_auto_disconnect >= cooldown


def autojoin_text_channel(
    autojoin: Mapping[int, int], *, member_is_bot: bool, before_id: int | None, after_id: int | None, connected: bool
) -> int | None:
    """自動接続するなら読み上げるテキストチャンネルの ID、しないなら None。

    Bot 以外のメンバーが、登録されたボイスチャンネルに入った（移動を含む）とき、Bot がまだ接続していなければ接続する。
    """
    if member_is_bot or connected or after_id is None or before_id == after_id:
        return None
    return autojoin.get(after_id)


def with_name(text: str, name: str) -> str:
    """本文の前に「名前、」を付ける（切り詰めは本文だけに済ませてから呼ぶ）。"""
    return f"{name}、{text}"


def chunk_lines(lines: Sequence[str], limit: int = 1900) -> list[str]:
    """行を改行でつなぎ、1つあたり ``limit`` 文字以内のかたまりに分ける（Discord の2000文字制限対策）。

    1行が ``limit`` を超える場合はその行を途中で分割する。
    """
    chunks: list[str] = []
    current = ""
    for line in lines:
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def gen_sd_text(msg: str) -> str:
    """「突然の死」風のテキストを生成する。"""
    length = sum(2 if east_asian_width(ch) in "FWA" else 1 for ch in msg)
    top = "＿人" + "人" * (length // 2) + "人＿"
    bottom = "￣Y" + "^Y" * (length // 2) + "^Y￣"
    return f"{top}\n＞　{msg}　＜\n{bottom}"
