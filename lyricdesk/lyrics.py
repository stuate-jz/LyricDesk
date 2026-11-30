"""歌词搜索、下载、解析与本地缓存。"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

import requests

from .config import cache_dir
from .lyricdoc import LyricDoc
from .lyricdoc import LyricLine as DocLyricLine
from .lyricdoc import LyricWord, estimate_lrc_words, parse_inline_words
from .titles import clean_title, is_variant_title, variant_speed

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
QQ_HEADERS = {
    "User-Agent": UA,
    "Referer": "https://y.qq.com/portal/player.html",
    "Accept": "application/json, text/plain, */*",
}
QQ_SEARCH_URL = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
QQ_MUSICU_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
QQ_LEGACY_LYRIC_URL = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
NE_SEARCH_URL = "https://music.163.com/api/search/get/web"
NE_LYRIC_URL = "https://music.163.com/api/song/lyric"
KG_SEARCH_URL = "http://mobilecdn.kugou.com/api/v3/search/song"
KG_MATCH_URL = "http://krcs.kugou.com/search"
KG_LYRIC_URL = "http://lyrics.kugou.com/download"
LRCLIB_URL = "https://lrclib.net/api"

NE_HEADERS = {"User-Agent": UA, "Referer": "https://music.163.com/"}
KG_HEADERS = {"User-Agent": UA, "Referer": "https://www.kugou.com/"}

MISS_TTL = 60.0
# 7：区分真实字级与普通 LRC 估算字级，避免选源误判
CACHE_VERSION = 7
TIMEOUT = 3.0
# 行级歌词到手后，逐字增强最多再等这么久；超时不影响已经取得的正文。
ENHANCEMENT_BUDGET = 7.5

_SESSION = requests.Session()
_SESSION.headers.update(QQ_HEADERS)

_TIME_TAG = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_CREDIT_RE = re.compile(
    r"^\s*(?:"
    r"作词|作曲|编曲|演唱|原唱|制作人|制作|监制|出品|统筹|视觉|封面|策划|发行|词曲|词|曲|"
    r"(?:人声|和声)?录音(?:师|棚|室)?|混音(?:师|室)?|母带(?:师|室)?|和声|"
    r"吉他|贝斯|鼓|键盘|弦乐|OP|SP|"
    r"lyrics?\s*(?:by|edit\w*)?|music\s*by|written\s*by|composed\s*by|arranged\s*by|"
    r"produced\s*by|mixed\s*by|mastered\s*by|vocal\s*(?:edit\w*|by)?|"
    r"lyricist|composer|arranger|producer|mixing|mastering|"
    r"guitar|bass|drums|piano|strings|recording|label"
    r")\s*[:：]",
    re.IGNORECASE,
)
_BRACKET_ONLY = re.compile(r"^[\[【(（].*[\]】)）]$")
# 「XX：YY」这种短行——歌词里极少出现冒号，前 30 秒里的基本是署名/版权信息
_COLON_LABEL = re.compile(r"^.{0,12}?[:：]")

# 开头这一段里出现的署名行和「歌名 - 歌手」标题行都当作噪声丢掉
_CREDIT_WINDOW = 30.0


# ----------------------------------------------------------------------
# 数据结构
# ----------------------------------------------------------------------


@dataclass
class LyricLine:
    time: float
    text: str
    end: float = 0.0
    words: list[LyricWord] = field(default_factory=list)
    trans: str = ""
    roma: str = ""

    @property
    def is_gap(self) -> bool:
        return not self.text.strip()

    @property
    def has_real_words(self) -> bool:
        return any(word.text and not word.estimated for word in self.words)


@dataclass
class Lyrics:
    lines: list[LyricLine]
    source: str
    title: str
    artist: str
    albummid: str = ""
    album: str = ""
    cover_url: str = ""
    provider: str = ""
    track_key: str = ""
    match_score: float = 0.0
    track_duration: float = 0.0
    doc: LyricDoc | None = None

    def index_at(self, position: float) -> int:
        """返回 position 时刻应高亮的行号；无歌词时返回 -1。"""
        if not self.lines:
            return -1
        lo, hi = 0, len(self.lines) - 1
        if position < self.lines[0].time:
            return -1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.lines[mid].time <= position:
                lo = mid
            else:
                hi = mid - 1
        return lo

    @property
    def real_word_lines(self) -> int:
        return sum(1 for line in self.lines if line.has_real_words)

    @classmethod
    def from_doc(
        cls,
        doc: LyricDoc,
        title: str,
        artist: str,
    ) -> "Lyrics":
        lines = [
            LyricLine(
                time=float(line.time),
                text=line.text,
                end=float(line.end),
                words=list(line.words),
                trans=line.trans,
                roma=line.roma,
            )
            for line in doc.lines
        ]
        return cls(
            lines=lines,
            source=doc.source,
            title=title,
            artist=artist,
            provider=doc.provider,
            track_key=doc.track_key,
            doc=doc,
        )

    def to_doc(self) -> LyricDoc:
        doc_lines = [
            DocLyricLine(
                time=float(line.time),
                end=float(line.end or line.time + 2.5),
                text=line.text,
                words=list(line.words),
                trans=line.trans,
                roma=line.roma,
            )
            for line in self.lines
        ]
        provider = self.provider or self.source.lower()
        doc = LyricDoc(
            lines=doc_lines,
            source=self.source,
            provider=provider,
            track_key=self.track_key,
        )
        self.doc = doc
        self.provider = provider
        return doc


# ----------------------------------------------------------------------
# 文本规范化与打分
# ----------------------------------------------------------------------


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[\s\-_·、,，.。!！?？'\"“”‘’()（）\[\]【】]", "", text)
    return text


def _ratio(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def score_candidate(candidate: dict, title: str, artist: str, duration: float) -> float:
    cand_title = normalize(candidate.get("title") or "")
    cand_artist = normalize(candidate.get("artist") or "")
    want_title = normalize(title)
    want_artist = normalize(artist)

    title_score = _ratio(want_title, cand_title)
    artist_score = _ratio(want_artist, cand_artist) if want_artist else 0.0
    base = 0.60 * title_score + 0.40 * artist_score

    cand_dur = float(candidate.get("duration") or 0.0)
    if duration > 5 and cand_dur > 5:
        ratio = abs(duration - cand_dur) / max(duration, 1.0)
        if ratio > 0.08:
            return 0.0
        # 时长是最能区分「同一首歌的不同版本」的线索：
        # Live / 抖音剪辑 / 翻唱 的时间轴对不上，多半是因为选错了版本。
        delta = abs(duration - cand_dur)
        if delta <= 3.0:
            return min(1.0, base + 0.15)      # 时长几乎一致，优先
        if delta <= 8.0:
            return base * 0.95
        if delta <= 20.0:
            return base * 0.75                # 可能是另一个版本了
        return base * 0.45                    # 差太多，基本不可能是同一首
    return base


def make_candidate(title, artist, duration, **extra) -> dict:
    """所有歌词源统一成同一种候选结构。"""
    return {
        "title": (title or "").strip(),
        "artist": (artist or "").strip(),
        "duration": float(duration or 0.0),
        "extra": extra,
    }


# ----------------------------------------------------------------------
# QQ音乐
# ----------------------------------------------------------------------


def search_qq(query: str, limit: int = 8) -> list[dict]:
    response = _SESSION.get(
        QQ_SEARCH_URL,
        params={
            "p": 1,
            "n": limit,
            "w": query,
            "format": "json",
            "cr": 1,
            "t": 0,
        },
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    payload = response.json()
    songs = payload.get("data", {}).get("song", {}).get("list", []) or []

    results: list[dict] = []
    for song in songs:
        singers = song.get("singer") or []
        if isinstance(singers, str):
            artist = singers
        else:
            artist = "/".join(s.get("name", "") for s in singers if isinstance(s, dict))
        mid = song.get("songmid") or song.get("mid")
        if not mid:
            continue
        results.append(
            make_candidate(
                song.get("songname") or song.get("title"),
                artist,
                song.get("interval"),
                songmid=mid,
                songid=song.get("songid") or song.get("id"),
                albummid=song.get("albummid") or "",
                album=song.get("albumname") or "",
            )
        )
    return results


def fetch_qq_lyric_candidate(candidate: dict) -> str | None:
    extra = candidate.get("extra") or {}
    return fetch_qq_lyric(extra.get("songmid", ""), extra.get("songid"))


# ----------------------------------------------------------------------
# 酷狗音乐
# ----------------------------------------------------------------------


def search_kugou(query: str, limit: int = 8) -> list[dict]:
    response = requests.get(
        KG_SEARCH_URL,
        params={"format": "json", "keyword": query, "page": 1, "pagesize": limit},
        headers=KG_HEADERS,
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    items = ((response.json().get("data") or {}).get("info")) or []
    results = []
    for item in items:
        if not item.get("hash"):
            continue
        results.append(
            make_candidate(
                item.get("songname"),
                item.get("singername"),
                item.get("duration"),
                hash=item.get("hash"),
                album_id=item.get("album_id", 0),
            )
        )
    return results


def fetch_kugou_lyric(candidate: dict) -> str | None:
    extra = candidate.get("extra") or {}
    response = requests.get(
        KG_MATCH_URL,
        params={
            "ver": 1,
            "man": "yes",
            "client": "mobi",
            "hash": extra.get("hash"),
            "album_id": extra.get("album_id", 0),
            "duration": int(candidate.get("duration") or 0),
        },
        headers=KG_HEADERS,
        timeout=TIMEOUT,
    )
    candidates = response.json().get("candidates") or []
    for item in candidates[:3]:
        try:
            detail = requests.get(
                KG_LYRIC_URL,
                params={
                    "ver": 1,
                    "client": "pc",
                    "id": item.get("id"),
                    "accesskey": item.get("accesskey"),
                    "fmt": "lrc",
                    "charset": "utf8",
                },
                headers=KG_HEADERS,
                timeout=TIMEOUT,
            )
            content = detail.json().get("content")
        except Exception:
            continue
        if content:
            return base64.b64decode(content).decode("utf-8", "replace")
    return None


# ----------------------------------------------------------------------
# 网易云音乐
# ----------------------------------------------------------------------


def search_netease(query: str, limit: int = 8) -> list[dict]:
    response = requests.post(
        NE_SEARCH_URL,
        data={"s": query, "type": 1, "offset": 0, "limit": limit},
        headers=NE_HEADERS,
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    songs = ((response.json().get("result") or {}).get("songs")) or []
    results = []
    for song in songs:
        if not song.get("id"):
            continue
        artists = song.get("artists") or []
        artist = "/".join(a.get("name", "") for a in artists if isinstance(a, dict))
        results.append(
            make_candidate(
                song.get("name"),
                artist,
                (song.get("duration") or 0) / 1000.0,
                songid=song.get("id"),
            )
        )
    return results


def fetch_netease_lyric(candidate: dict) -> str | None:
    song_id = (candidate.get("extra") or {}).get("songid")
    if not song_id:
        return None
    response = requests.get(
        NE_LYRIC_URL,
        params={"id": song_id, "lv": -1, "kv": -1, "tv": -1},
        headers=NE_HEADERS,
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    return ((response.json().get("lrc") or {}).get("lyric")) or None


def fetch_qq_lyric(songmid: str, songid: int | None) -> str | None:
    """优先走 musicu 接口（新版歌曲也能拿到带时间轴的 LRC）。"""
    if songid:
        try:
            text = _qq_lyric_musicu(songmid, int(songid))
            if text:
                return text
        except Exception:
            pass
    try:
        text = _qq_lyric_legacy(songmid)
        if text:
            return text
    except Exception:
        pass
    return None


def _b64_decode(value: str) -> str:
    padded = value + "=" * (-len(value) % 4)
    return base64.b64decode(padded).decode("utf-8", "replace")


def _qq_lyric_musicu(songmid: str, songid: int) -> str | None:
    payload = {
        "comm": {
            "ct": 11,
            "cv": "1003006",
            "v": "1003006",
            "uin": "0",
            "format": "json",
            "platform": "wk_v17",
        },
        "req_1": {
            "module": "music.musichallSong.PlayLyricInfo",
            "method": "GetPlayLyricInfo",
            "param": {"songMID": songmid, "songID": songid, "format": 1, "style": 1},
        },
    }
    response = _SESSION.get(
        QQ_MUSICU_URL,
        params={"format": "json", "data": json.dumps(payload, ensure_ascii=False)},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    data = response.json().get("req_1", {}).get("data", {}) or {}
    lyric = data.get("lyric")
    if not lyric:
        return None
    return _b64_decode(lyric)


def _qq_lyric_legacy(songmid: str) -> str | None:
    response = _SESSION.get(
        QQ_LEGACY_LYRIC_URL,
        params={"songmid": songmid, "format": "json", "g_tk": 5381},
        timeout=TIMEOUT,
    )
    response.raise_for_status()
    data = response.json()
    lyric = data.get("lyric")
    if not lyric:
        return None
    return _b64_decode(lyric)


# ----------------------------------------------------------------------
# 开放歌词库兜底
# ----------------------------------------------------------------------


def search_lrclib(title: str, artist: str, duration: float) -> str | None:
    headers = {"User-Agent": "LyricDesk/1.0 (local desktop widget)"}
    try:
        response = requests.get(
            f"{LRCLIB_URL}/get",
            params={
                "track_name": title,
                "artist_name": artist,
                "duration": round(duration),
            },
            headers=headers,
            timeout=TIMEOUT,
        )
        if response.status_code == 200:
            synced = response.json().get("syncedLyrics")
            if synced:
                return synced
    except Exception:
        pass
    try:
        response = requests.get(
            f"{LRCLIB_URL}/search",
            params={"track_name": f"{title} {artist}".strip()},
            headers=headers,
            timeout=TIMEOUT,
        )
        if response.status_code != 200:
            return None
        for item in response.json()[:5]:
            synced = item.get("syncedLyrics")
            if synced:
                return synced
    except Exception:
        pass
    return None


# ----------------------------------------------------------------------
# LRC 解析
# ----------------------------------------------------------------------


def parse_lrc(
    text: str, title: str = "", duration: float = 0.0, artist: str = ""
) -> list[LyricLine]:
    if not text:
        return []
    lines: list[LyricLine] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stamps = list(_TIME_TAG.finditer(raw))
        if not stamps:
            continue
        content = raw[stamps[-1].end():].strip()
        for match in stamps:
            minutes = int(match.group(1))
            seconds = float(match.group(2).replace(":", "."))
            stamp_time = minutes * 60 + seconds
            display, words = parse_inline_words(content, stamp_time)
            lines.append(
                LyricLine(
                    time=stamp_time,
                    text=display,
                    words=words,
                )
            )

    if not lines:
        return []

    lines.sort(key=lambda item: item.time)

    # 去掉重复时间戳产生的空行
    deduped: list[LyricLine] = []
    for line in lines:
        if deduped and abs(deduped[-1].time - line.time) < 0.001:
            if not deduped[-1].text and line.text:
                deduped[-1] = line
            continue
        deduped.append(line)

    norm_title = normalize(title)
    norm_title_artist = normalize(f"{title}{artist}") if artist else ""
    cleaned: list[LyricLine] = []
    for line in deduped:
        text_value = line.text.strip()
        if line.time < _CREDIT_WINDOW:
            if _CREDIT_RE.match(text_value) or _BRACKET_ONLY.match(text_value):
                continue
            if text_value:
                if len(text_value) <= 45 and _COLON_LABEL.match(text_value):
                    continue
                simplified = normalize(text_value)
                if norm_title and simplified == norm_title:
                    continue
                if norm_title_artist and simplified == norm_title_artist:
                    continue
                # 「歌名 (副标题) - 歌手」这类标题行
                if (
                    norm_title
                    and simplified.startswith(norm_title)
                    and len(simplified) <= len(norm_title) + 32
                ):
                    continue
        cleaned.append(
            LyricLine(
                time=line.time,
                end=line.end,
                text=text_value,
                words=list(line.words),
                trans=line.trans,
                roma=line.roma,
            )
        )

    if not cleaned:
        cleaned = deduped

    tail = duration if duration > cleaned[-1].time else cleaned[-1].time + 6.0
    for index, line in enumerate(cleaned):
        line.end = cleaned[index + 1].time if index + 1 < len(cleaned) else tail
        if line.end <= line.time:
            line.end = line.time + 2.5
        if line.words:
            for word_index, word in enumerate(line.words):
                end = (
                    line.words[word_index + 1].time
                    if word_index + 1 < len(line.words)
                    else line.end
                )
                word.dur = max(0.01, end - word.time)

    estimate_lrc_words(cleaned)

    return cleaned


# ----------------------------------------------------------------------
# 缓存
# ----------------------------------------------------------------------


def _cache_path(key: str) -> Path:
    digest = hashlib.md5(key.encode("utf-8")).hexdigest()
    return cache_dir() / f"{digest}.json"


def _track_cache_key(
    title: str,
    artist: str,
    provider: str,
    track_key: str,
    duration: float = 0.0,
    speed: float = 1.0,
) -> str:
    # track_key 区分同一播放器里的不同版本；provider 区分不同曲库的歌词。
    return (
        f"{normalize(title)}|{normalize(artist)}|"
        f"{provider or '-'}|{track_key or '-'}|"
        f"{int(round(float(duration or 0.0)))}|{round(float(speed or 1.0), 2):.2f}"
    )


def load_cached(
    title: str,
    artist: str,
    provider: str = "",
    track_key: str = "",
    duration: float = 0.0,
    speed: float = 1.0,
) -> Lyrics | None:
    path = _cache_path(
        _track_cache_key(title, artist, provider, track_key, duration, speed)
    )
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if data.get("v") != CACHE_VERSION:
        return None
    if data.get("kind") == "miss":
        if time.time() - data.get("ts", 0) < MISS_TTL:
            return Lyrics(
                lines=[],
                source="miss",
                title=title,
                artist=artist,
                track_key=data.get("track_key", track_key),
            )
        return None
    if data.get("kind") != "lyrics":
        return None
    lines: list[LyricLine] = []
    for item in data.get("lines", []):
        if len(item) < 3:
            continue
        words = [
            LyricWord(
                time=float(word[0]),
                dur=float(word[1]),
                text=str(word[2]),
                estimated=bool(word[3]) if len(word) > 3 else False,
            )
            for word in item[4]
            if isinstance(word, (list, tuple)) and len(word) >= 3
        ] if len(item) > 4 and isinstance(item[4], list) else []
        lines.append(
            LyricLine(
                time=float(item[0]),
                text=str(item[1]),
                end=float(item[2]),
                words=words,
                trans=str(item[3] or "") if len(item) > 3 else "",
                roma=str(item[5] or "") if len(item) > 5 else "",
            )
        )
    result = Lyrics(
        lines=lines,
        source=data.get("source", "cache"),
        title=data.get("title", title),
        artist=data.get("artist", artist),
        albummid=data.get("albummid", ""),
        album=data.get("album", ""),
        provider=data.get("provider", provider),
        track_key=data.get("track_key", track_key),
        match_score=float(data.get("match_score", 0.0) or 0.0),
        track_duration=float(data.get("track_duration", 0.0) or 0.0),
    )
    if lines:
        result.to_doc()
    return result


def save_cached(
    title: str,
    artist: str,
    lyrics: Lyrics,
    provider: str = "",
    track_key: str = "",
    duration: float = 0.0,
    speed: float = 1.0,
) -> None:
    provider = lyrics.provider or provider
    track_key = lyrics.track_key or track_key
    path = _cache_path(
        _track_cache_key(title, artist, provider, track_key, duration, speed)
    )
    try:
        if not lyrics.lines:
            payload = {"v": CACHE_VERSION, "kind": "miss", "ts": time.time()}
        else:
            payload = {
                "v": CACHE_VERSION,
                "kind": "lyrics",
                "source": lyrics.source,
                "title": lyrics.title,
                "artist": lyrics.artist,
                "albummid": lyrics.albummid,
                "album": lyrics.album,
                "provider": provider,
                "track_key": track_key,
                "match_score": float(lyrics.match_score),
                "track_duration": float(lyrics.track_duration),
                "saved": time.time(),
                "lines": [
                    [
                        line.time,
                        line.text,
                        line.end,
                        line.trans,
                        [
                            [word.time, word.dur, word.text, word.estimated]
                            for word in line.words
                        ],
                        line.roma,
                    ]
                    for line in lyrics.lines
                ],
            }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


# ----------------------------------------------------------------------
# 主入口
# ----------------------------------------------------------------------


# 歌词源优先级：中文曲库覆盖从好到差，最后用开放的 LRCLIB 兜底
_PROVIDERS: tuple[tuple[str, str, callable, callable], ...] = (
    ("qq", "QQ音乐", search_qq, fetch_qq_lyric_candidate),
    ("kugou", "酷狗", search_kugou, fetch_kugou_lyric),
    ("netease", "网易云", search_netease, fetch_netease_lyric),
)

GOOD_MATCH = 0.90   # 到这一步就不再看后面的源
MIN_MATCH = 0.72    # 低于这个分数宁可不显示，避免同名翻唱/剪辑版串词

# 歌词至少要覆盖到歌曲时长的这个比例，否则就换下一个候选。
# 有些曲库的同名条目只有半首（试过一首 200 秒的歌歌词只到 59 秒，
# 结果后半段一直停在最后一行不动），所以要按「覆盖度」再筛一遍。
MIN_COVERAGE = 0.6
MAX_CANDIDATE_TRIES = 4


def _coverage(lines: list[LyricLine], duration: float) -> float:
    """歌词覆盖了歌曲时长的多少（不知道时长就不判断，直接算满分）。"""
    if not lines or duration <= 15.0:
        return 1.0
    return min(1.0, max(0.0, lines[-1].time / duration))


def _lyric_log(message: str) -> None:
    """把选源结果写到缓存目录的 lyrics.log，方便现场排查串词。"""
    try:
        path = cache_dir() / "lyrics.log"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except Exception:
        pass


def _lyric_log_fetch(
    event: str,
    track: str,
    *,
    elapsed: float | None = None,
    detail: str = "",
) -> None:
    """记录一次取词生命周期；track 与耗时是排查串词的最小现场信息。"""
    parts = [event, f"track={track or '-'}"]
    if elapsed is not None:
        parts.append(f"elapsed={max(0.0, float(elapsed)):.2f}s")
    if detail:
        parts.append(detail)
    _lyric_log(" ".join(parts))


def _text_similarity(left: Lyrics, right: Lyrics) -> float:
    a = "".join(normalize(line.text) for line in left.lines[:20])
    b = "".join(normalize(line.text) for line in right.lines[:20])
    return _ratio(a, b)


def _duration_closeness(lyrics: Lyrics, duration: float) -> float:
    candidate = float(lyrics.track_duration or 0.0)
    if duration <= 5.0 or candidate <= 5.0:
        return 0.7
    return max(0.0, 1.0 - abs(candidate - duration) / max(duration, 1.0))


def _select_document(
    outcomes: list[tuple[float, Lyrics]], duration: float
) -> Lyrics | None:
    """在多个候选文档之间按时长、正文和行数做一次交叉校验。"""
    if not outcomes:
        return None
    ranked = sorted(
        outcomes,
        key=lambda item: (
            item[0] * (0.72 + 0.28 * _duration_closeness(item[1], duration)),
            len(item[1].lines),
        ),
        reverse=True,
    )
    winner = ranked[0][1]
    if len(ranked) < 2:
        _lyric_log(
            f"入选 provider={winner.provider or '-'} source={winner.source or '-'} "
            f"lines={len(winner.lines)} duration={winner.track_duration:.1f} "
            f"score={ranked[0][0]:.3f} reason=唯一通过时长与覆盖度校验"
        )
        return winner
    runner_up = ranked[1][1]
    similarity = _text_similarity(winner, runner_up)
    first_gap = 0.0
    if winner.lines and runner_up.lines:
        first_gap = abs(winner.lines[0].time - runner_up.lines[0].time)
    ratio = len(winner.lines) / max(1, len(runner_up.lines))

    if first_gap > 5.0 or similarity < 0.60:
        winner = max(
            (winner, runner_up),
            key=lambda item: _duration_closeness(item, duration),
        )
        reason = (
            f"正文相似度 {similarity:.2f}，首行差 {first_gap:.1f}s，"
            "按时长接近度选择"
        )
    elif ratio < 0.70 or ratio > 1.43:
        winner = max((winner, runner_up), key=lambda item: len(item.lines))
        reason = f"行数比 {ratio:.2f}，选择歌词更完整的一份"
    else:
        reason = f"正文相似度 {similarity:.2f}，综合分最高"

    for weight, lyrics in ranked:
        verdict = "入选" if lyrics is winner else "被拒"
        _lyric_log(
            f"{verdict} provider={lyrics.provider or '-'} "
            f"source={lyrics.source or '-'} lines={len(lyrics.lines)} "
            f"duration={lyrics.track_duration:.1f} score={weight:.3f} "
            f"reason={reason if lyrics is winner else '综合校验未胜出'}"
        )
    return winner


def _provider_of(key: str) -> tuple[str, callable]:
    for item_key, label, _search, resolver in _PROVIDERS:
        if item_key == key:
            return label, resolver
    return key, None


def provider_for_player(app_id: str) -> str:
    """正在用哪个播放器，就优先用哪一家的歌词。

    同一家曲库的歌词，通常就是那个播放器正在显示的那一版 —— 时间轴
    最容易对上（Live 版、剪辑版的差别多半就出在跨库取词上）。
    """
    lowered = (app_id or "").lower()
    if "qqmusic" in lowered:
        return "qq"
    if "cloudmusic" in lowered or "netease" in lowered:
        return "netease"
    if "kugou" in lowered:
        return "kugou"
    return ""


def _try_candidate(
    entry: tuple[float, str, dict], title: str, artist: str, duration: float
) -> tuple[float, Lyrics] | None:
    """抓这个候选的歌词，返回 (综合分, 歌词)；抓不到返回 None。"""
    score, key, candidate = entry
    label, resolver = _provider_of(key)
    if resolver is None:
        return None
    try:
        raw = resolver(candidate)
    except Exception:  # noqa: BLE001
        return None
    lines = parse_lrc(raw or "", title, duration, artist)
    if not lines:
        return None
    extra = candidate.get("extra") or {}
    lyrics = Lyrics(
        lines=lines,
        source=label,
        title=candidate.get("title") or title,
        artist=candidate.get("artist") or artist,
        albummid=extra.get("albummid", ""),
        album=extra.get("album", ""),
        provider=key,
        match_score=score,
        track_duration=float(candidate.get("duration") or duration or 0.0),
    )
    lyrics.to_doc()
    # 匹配分和覆盖度各占一半：宁可要一个名字稍微差点但歌词完整的
    weight = score * (0.5 + 0.5 * _coverage(lines, duration))
    return weight, lyrics


def _lyrics_for_lock(
    lock: dict,
    title: str,
    artist: str,
    duration: float,
    track_key: str,
) -> Lyrics | None:
    provider = str(lock.get("provider") or "")
    if provider == "netease-official":
        from .lyricdoc import validate
        from .sources import netease as netease_source

        song_id = str(lock.get("song_id") or "")
        doc = netease_source.fetch_doc(song_id, track_key or song_id)
        if doc is None or not validate(doc, duration)[0]:
            return None
        result = Lyrics.from_doc(doc, title, artist)
        result.track_key = track_key
        result.match_score = 1.0
        result.track_duration = duration
        return result

    candidate = {
        "title": lock.get("title") or title,
        "artist": lock.get("artist") or artist,
        "duration": float(lock.get("duration") or duration or 0.0),
        "extra": dict(lock.get("extra") or {}),
    }
    outcome = _try_candidate(
        (1.0, provider, candidate), title, artist, duration
    )
    if outcome is None:
        return None
    result = outcome[1]
    result.track_key = track_key
    return result


def discover_candidates(
    title: str,
    artist: str,
    duration: float,
    prefer: str = "",
    song_id: str = "",
    limit: int = 3,
) -> list[dict]:
    """列出可供手动选择的歌词候选，带上行数、首句和文档。"""
    title = clean_title(title) or title
    artist = clean_title(artist) or artist
    variant = is_variant_title(title)
    entries: list[tuple[float, str, dict]] = []
    if prefer == "netease" and song_id:
        from .lyricdoc import validate
        from .sources import netease as netease_source

        try:
            doc = netease_source.fetch_doc(song_id, song_id)
        except Exception:
            doc = None
        if doc is not None and validate(doc, duration)[0]:
            lyrics = Lyrics.from_doc(doc, title, artist)
            lyrics.match_score = 1.0
            lyrics.track_duration = duration
            entries.append(
                (
                    1.0,
                    "netease-official",
                    {
                        "title": title,
                        "artist": artist,
                        "duration": duration,
                        "extra": {"song_id": song_id},
                        "_lyrics": lyrics,
                    },
                )
            )

    queries = [f"{title} {artist}".strip(), title]
    for key, _label, search, _resolver in _PROVIDERS:
        if variant and key != prefer:
            continue
        candidates: list[dict] = []
        for query in queries:
            try:
                candidates = search(query)
            except Exception:
                candidates = []
            if candidates:
                break
        best: tuple[float, dict] | None = None
        for candidate in candidates:
            score = score_candidate(candidate, title, artist, duration)
            if score < MIN_MATCH:
                continue
            if best is None or score > best[0]:
                best = (score, candidate)
        if best is not None:
            entries.append((best[0], key, best[1]))

    results: list[dict] = []
    seen: set[tuple[str, str, int]] = set()
    for score, key, candidate in sorted(entries, key=lambda item: -item[0]):
        lyrics = candidate.pop("_lyrics", None)
        if lyrics is None:
            outcome = _try_candidate((score, key, candidate), title, artist, duration)
            if outcome is None:
                continue
            lyrics = outcome[1]
        signature = (
            lyrics.provider,
            normalize(lyrics.title),
            int(round(lyrics.track_duration or duration or 0.0)),
        )
        if signature in seen:
            continue
        seen.add(signature)
        results.append(
            {
                "provider": key,
                "label": lyrics.source or key,
                "title": lyrics.title,
                "artist": lyrics.artist,
                "duration": float(lyrics.track_duration or duration or 0.0),
                "lines": len(lyrics.lines),
                "first": lyrics.lines[0].text if lyrics.lines else "",
                "lyrics": lyrics,
                "lock": {
                    "provider": key,
                    "title": candidate.get("title") or title,
                    "artist": candidate.get("artist") or artist,
                    "duration": float(candidate.get("duration") or duration or 0.0),
                    "extra": dict(candidate.get("extra") or {}),
                    "song_id": str(
                        (candidate.get("extra") or {}).get("song_id")
                        or (candidate.get("extra") or {}).get("songid")
                        or song_id
                        if key == "netease-official"
                        else ""
                    ),
                },
            }
        )
        if len(results) >= limit:
            break
    return results


def fetch(
    title: str, artist: str, duration: float = 0.0, prefer: str = ""
) -> Lyrics:
    """按「歌名 + 歌手」在多个曲库中找最合适的一首，取回带时间轴的歌词。

    prefer 是优先使用的曲库 key（qq / kugou / netease）——
    用户在放哪个播放器，就先试它自己家的曲库。

    视频平台的标题常带 `_哔哩哔哩_bilibili` / `【4K修复】` 这类噪声，
    搜曲库之前先洗一遍；歌曲 key（settings.song_offsets）仍用原始标题，不受影响。
    """
    title = clean_title(title) or (title or "")
    artist = clean_title(artist) or (artist or "")
    variant = is_variant_title(title)

    queries = []
    if artist:
        queries.append(f"{title} {artist}".strip())
    if title:
        queries.append(title)

    providers = list(_PROVIDERS)
    if prefer:
        providers = [item for item in providers if item[0] == prefer] + [
            item for item in providers if item[0] != prefer
        ]
    if variant:
        # 变速 / remix 等版本只能相信正在播放的平台；跨库原版一定会错位。
        providers = [item for item in providers if item[0] == prefer][:1]
        if not providers:
            _lyric_log(
                f"被拒 title={title!r} reason=版本标题但没有同平台歌词源"
            )
            return Lyrics(lines=[], source="", title=title, artist=artist)

    def best_of(key: str, search) -> tuple[float, str, dict] | None:
        """并发试两个关键词；遇到 HTTP 错误立即放弃该曲库。"""
        workers = min(2, len(queries))
        executor = ThreadPoolExecutor(
            max_workers=max(1, workers), thread_name_prefix=f"lyric-{key}"
        )
        futures = {
            executor.submit(search, query): query
            for query in queries
        }
        try:
            primary = next(iter(futures))
            try:
                candidates = primary.result()
            except requests.HTTPError:
                return None
            except Exception:  # noqa: BLE001
                candidates = []
            if candidates:
                local: tuple[float, str, dict] | None = None
                for candidate in candidates:
                    score = score_candidate(candidate, title, artist, duration)
                    if local is None or score > local[0]:
                        local = (score, key, candidate)
                return local

            # 优先关键词为空或失败时，另一个已并发启动的关键词就是兜底。
            for future in futures:
                if future is primary:
                    continue
                try:
                    candidates = future.result()
                except requests.HTTPError:
                    return None
                except Exception:  # noqa: BLE001
                    continue
                if not candidates:
                    continue
                local: tuple[float, str, dict] | None = None
                for candidate in candidates:
                    score = score_candidate(candidate, title, artist, duration)
                    if local is None or score > local[0]:
                        local = (score, key, candidate)
                return local
            return None
        finally:
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)

    pool: list[tuple[float, str, dict]] = []
    attempted: set[str] = set()
    executor = ThreadPoolExecutor(
        max_workers=max(1, min(3, len(providers))),
        thread_name_prefix="lyric-provider",
    )
    futures = {
        executor.submit(best_of, key, search): key
        for key, _label, search, _resolver in providers
    }
    try:
        for future in as_completed(futures):
            key = futures[future]
            attempted.add(key)
            try:
                local = future.result()
            except Exception:  # noqa: BLE001
                continue
            if local is None:
                continue
            score, _entry_key, candidate = local
            if score <= 0.0:
                _lyric_log(
                    f"被拒 provider={key} title={candidate.get('title')!r} "
                    f"duration={float(candidate.get('duration') or 0):.1f} "
                    f"reason=时长比例超过 8%"
                )
                continue
            pool.append(local)
            # 标题、歌手和时长都几乎完全一致时直接采用该平台；其余源
            # 会留在后台跑完本轮，不阻塞当前取词。
            if score >= 0.98:
                break
            if len(pool) >= 2:
                break
    finally:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=False, cancel_futures=True)

    pool.sort(key=lambda item: -item[0])
    # 分数太低的直接不要，宁可不显示
    pool = [item for item in pool if item[0] >= MIN_MATCH]

    outcomes: list[tuple[float, Lyrics]] = []
    best_effort: tuple[float, Lyrics] | None = None
    tried = 0
    for entry in pool:
        if tried >= MAX_CANDIDATE_TRIES:
            break
        tried += 1
        outcome = _try_candidate(entry, title, artist, duration)
        if outcome is None:
            continue
        weight, lyrics = outcome
        coverage = _coverage(lyrics.lines, duration)
        if coverage >= MIN_COVERAGE:
            outcomes.append((weight, lyrics))
            continue
        # 歌词明显不全（或者根本不是这首歌），先记着，继续看别的源
        if best_effort is None or weight > best_effort[0]:
            best_effort = (weight, lyrics)

    # 只有当前候选覆盖不全时才回头试没跑完的源，避免正常命中后继续串行等待。
    if not outcomes:
        for key, _label, search, _resolver in providers:
            if key in attempted:
                continue
            local = best_of(key, search)
            if local is None or local[0] < MIN_MATCH:
                continue
            outcome = _try_candidate(local, title, artist, duration)
            if outcome is None:
                continue
            weight, lyrics = outcome
            if _coverage(lyrics.lines, duration) >= MIN_COVERAGE:
                outcomes.append((weight, lyrics))
                continue
            if best_effort is None or weight > best_effort[0]:
                best_effort = (weight, lyrics)

    chosen = _select_document(outcomes, duration)
    if chosen is not None:
        return chosen
    if best_effort is not None:
        _lyric_log(
            f"入选 provider={best_effort[1].provider or '-'} "
            f"reason=所有候选覆盖不足，使用最佳尽力候选"
        )
        return best_effort[1]

    raw = search_lrclib(title, artist, duration)
    lines = parse_lrc(raw or "", title, duration, artist)
    if lines:
        _lyric_log(f"入选 provider=lrclib lines={len(lines)} reason=曲库无结果")
        return Lyrics(lines=lines, source="LRCLIB", title=title, artist=artist)

    _lyric_log(f"被拒 title={title!r} reason=没有通过时长与内容校验的候选")
    return Lyrics(lines=[], source="", title=title, artist=artist)


def _real_word_ratio(lyrics: Lyrics) -> float:
    return lyrics.real_word_lines / max(1, len(lyrics.lines))


def _word_boundary_fit(lyrics: Lyrics) -> float:
    checked = 0
    good = 0
    for line in lyrics.lines:
        if not line.words:
            continue
        checked += 1
        if all(
            line.time - 0.15 <= word.time <= line.end + 0.15
            for word in line.words
            if word.text
        ):
            good += 1
    return good / max(1, checked)


def _word_density(lyrics: Lyrics) -> float:
    values = [
        len([word for word in line.words if word.text.strip()])
        for line in lyrics.lines
        if line.has_real_words
    ]
    if not values:
        return 0.0
    # 只用于两个都已有真实字级时间的源之间打破平局。把常见 5–30 字
    # 映射到 0–1，避免极长一行仅靠字多而胜出。
    median = sorted(values)[len(values) // 2]
    return min(1.0, median / 30.0)


def _select_real_word_source(candidates: list[Lyrics], duration: float) -> Lyrics | None:
    usable = [item for item in candidates if item.lines and item.real_word_lines]
    if not usable:
        return None
    return max(
        usable,
        key=lambda item: (
            _real_word_ratio(item),
            _word_boundary_fit(item),
            _coverage(item.lines, duration),
            _word_density(item),
            len(item.lines),
        ),
    )


def _lyrics_from_doc(
    doc: LyricDoc,
    title: str,
    artist: str,
    duration: float,
    track_key: str,
    score: float,
) -> Lyrics:
    result = Lyrics.from_doc(doc, title, artist)
    result.track_key = track_key
    result.match_score = score
    result.track_duration = float(duration or 0.0)
    return result


def fetch_enhanced(
    title: str,
    artist: str,
    duration: float = 0.0,
    prefer: str = "",
    track_key: str = "",
    song_id: str = "",
    partial=None,
    lock: dict | None = None,
) -> Lyrics:
    """优先用播放器自己的曲库 ID/逐字源，再回落到严格跨库匹配。

    ID 和逐字源都只认公开接口；任一环节失败都不影响行级歌词。
    """
    started = time.monotonic()
    from . import amll
    from . import netease_yrc
    from .lyricdoc import validate
    from .local_lyrics import find_local_doc
    from .sources import kugou as kugou_source
    from .sources import netease as netease_source

    cleaned_title = clean_title(title) or title
    cleaned_artist = clean_title(artist) or artist
    variant = is_variant_title(title)
    actual_duration = float(duration or 0.0)
    base_result: Lyrics | None = None
    real_candidates: list[Lyrics] = []

    if isinstance(lock, dict) and lock:
        try:
            locked = _lyrics_for_lock(
                lock, cleaned_title, cleaned_artist, duration, track_key
            )
        except Exception:
            locked = None
        if locked is not None and locked.lines:
            _lyric_log(
                f"入选 provider={locked.provider} track={track_key} "
                f"lines={len(locked.lines)} reason=用户手动锁定"
            )
            return locked

    if prefer == "netease" and song_id:
        try:
            doc = netease_yrc.get(song_id)
            if doc is None:
                doc = netease_source.fetch_doc(song_id, track_key or song_id)
            if doc is not None and validate(doc, duration)[0]:
                base_result = _lyrics_from_doc(
                    doc,
                    cleaned_title,
                    cleaned_artist,
                    duration,
                    track_key or song_id,
                    1.0,
                )
                actual_duration = float(duration or base_result.track_duration or 0.0)
                if base_result.real_word_lines:
                    real_candidates.append(base_result)
        except Exception:  # noqa: BLE001
            pass

    krc_executor: ThreadPoolExecutor | None = None
    krc_future = None
    if not (base_result is not None and base_result.real_word_lines):
        krc_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="lyric-krc"
        )
        krc_future = krc_executor.submit(
            kugou_source.fetch_doc,
            cleaned_title,
            cleaned_artist,
            duration,
            track_key or f"{cleaned_title}|{cleaned_artist}",
        )

    def stop_krc() -> None:
        if krc_executor is not None:
            krc_executor.shutdown(wait=False, cancel_futures=True)

    if base_result is None:
        try:
            base_result = fetch(title, artist, duration, prefer)
        except Exception:
            stop_krc()
            raise
        if variant and not base_result.lines:
            stop_krc()
            _lyric_log(
                f"被拒 title={title!r} reason=变速/remix 未取得同平台版本歌词"
            )
            return Lyrics(
                lines=[],
                source="",
                title=cleaned_title,
                artist=cleaned_artist,
            )
        base_result.track_key = track_key
        base_result.to_doc()
        actual_duration = float(
            duration or base_result.track_duration or 0.0
        )

    if partial is not None and base_result.lines:
        try:
            partial(base_result)
        except Exception:  # noqa: BLE001
            pass

    if base_result.real_word_lines:
        real_candidates.append(base_result)

    # 本地歌词先于网络增强；只有标题、歌手和唯一文件三项都满足才使用。
    if not real_candidates:
        try:
            local_doc = find_local_doc(
                cleaned_title,
                cleaned_artist,
                actual_duration,
                track_key or f"{cleaned_title}|{cleaned_artist}",
            )
            if local_doc is not None and validate(local_doc, actual_duration)[0]:
                local_result = _lyrics_from_doc(
                    local_doc,
                    cleaned_title,
                    cleaned_artist,
                    actual_duration,
                    track_key,
                    0.98,
                )
                if local_result.real_word_lines:
                    real_candidates.append(local_result)
                elif not base_result.lines or not base_result.real_word_lines:
                    # 同一版本的本机文件通常比跨库同名歌词更可靠；普通 LRC
                    # 虽然只有估算字级，也应在没有真实字级时替换网络估算稿。
                    base_result = local_result
        except Exception:  # noqa: BLE001
            pass

    if not real_candidates and krc_future is not None:
        # 有行级歌词但只有估算字级时，取回与主搜索并行加载的 KRC。
        try:
            remaining = max(
                0.05,
                ENHANCEMENT_BUDGET - (time.monotonic() - started),
            )
            doc = krc_future.result(timeout=remaining)
            if doc is not None and validate(doc, actual_duration)[0]:
                enhanced = _lyrics_from_doc(
                    doc,
                    cleaned_title,
                    cleaned_artist,
                    actual_duration,
                    track_key,
                    max(float(base_result.match_score), 0.9),
                )
                real_candidates.append(enhanced)
        except TimeoutError:
            _lyric_log(
                f"逐字增强超时 title={cleaned_title!r} "
                f"budget={ENHANCEMENT_BUDGET:.1f}s reason=保留已取得行级歌词"
            )
        except Exception:  # noqa: BLE001
            pass
        finally:
            stop_krc()
    elif krc_executor is not None:
        stop_krc()

    if (not real_candidates or not base_result.real_word_lines) and cleaned_artist:
        # AMLL 是人工逐词打轴。标题和至少一位歌手必须严格相等；
        # 播放器原生 ID 只在自己对应的平台信任。
        platform = {"netease": "ncm", "qq": "qq"}.get(prefer, "ncm")
        trusted_id = bool(song_id and prefer in ("netease", "qq"))
        remaining = ENHANCEMENT_BUDGET - (time.monotonic() - started)
        if remaining > 0.05:
            amll_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="lyric-amll"
            )
            amll_future = amll_executor.submit(
                amll.fetch_doc,
                platform,
                cleaned_title,
                cleaned_artist,
                actual_duration,
                track_key or f"{cleaned_title}|{cleaned_artist}",
                known_id=song_id,
                trusted_id=trusted_id,
            )
            try:
                doc = amll_future.result(timeout=remaining)
                if doc is not None and validate(doc, actual_duration)[0]:
                    amll_result = _lyrics_from_doc(
                        doc,
                        cleaned_title,
                        cleaned_artist,
                        actual_duration,
                        track_key,
                        0.97,
                    )
                    if amll_result.real_word_lines:
                        real_candidates.append(amll_result)
            except TimeoutError:
                _lyric_log(
                    f"AMLL增强超时 title={cleaned_title!r} "
                    f"budget={ENHANCEMENT_BUDGET:.1f}s reason=保留已取得歌词"
                )
            except Exception:  # noqa: BLE001
                pass
            finally:
                amll_executor.shutdown(wait=False, cancel_futures=True)

    chosen = _select_real_word_source(real_candidates, actual_duration)
    if chosen is not None:
        _lyric_log(
            f"入选 provider={chosen.provider or '-'} track={track_key} "
            f"lines={len(chosen.lines)} words={chosen.real_word_lines} "
            f"coverage={_real_word_ratio(chosen):.0%} "
            f"boundary={_word_boundary_fit(chosen):.2f} "
            "reason=真实字级多源选优"
        )
        return chosen

    if base_result.lines:
        return base_result
    if partial is not None:
        try:
            partial(base_result)
        except Exception:  # noqa: BLE001
            pass
    return base_result
