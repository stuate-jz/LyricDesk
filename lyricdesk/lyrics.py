"""歌词搜索、下载、解析与本地缓存。"""

from __future__ import annotations

import base64
import difflib
import hashlib
import json
import re
import time
import unicodedata
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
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
# 8：旧缓存可能是“先到先得”的行级稿，升级后重新做一次统一选优
CACHE_VERSION = 8
TIMEOUT = 3.0
# 一次性收齐全部候选的硬预算；具备近乎满逐字且严格匹配时提前收工。
ONE_SHOT_BUDGET = 5.0
# 5.0 秒后只再收已在途请求的线程调度余量，不再让候选主导等待。
# 验收硬上限 5.5 秒，这段时间用于避免恰好 5.01 秒到达的结果被判空。
ONE_SHOT_GRACE = 0.45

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
            match_score=float(doc.match_score or 0.0),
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
            match_score=float(self.match_score or 0.0),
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
    entry = _search_lrclib_entry(title, artist, duration)
    return entry[0] if entry is not None else None


def _search_lrclib_entry(
    title: str, artist: str, duration: float
) -> tuple[str, float] | None:
    """返回 LRCLIB 正文及其真实元数据匹配分。"""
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
            item = response.json()
            synced = item.get("syncedLyrics")
            if synced:
                score = score_candidate(
                    {
                        "title": item.get("trackName") or title,
                        "artist": item.get("artistName") or artist,
                        "duration": item.get("duration") or duration,
                    },
                    title,
                    artist,
                    duration,
                )
                return str(synced), score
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
        best: tuple[str, float] | None = None
        for item in response.json()[:5]:
            synced = item.get("syncedLyrics")
            if synced:
                score = score_candidate(item, title, artist, duration)
                if best is None or score > best[1]:
                    best = (str(synced), score)
        if best is not None:
            return best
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

MIN_MATCH = 0.72    # 低于这个分数宁可不显示，避免同名翻唱/剪辑版串词

# 歌词至少要覆盖到歌曲时长的这个比例，否则就换下一个候选。
# 有些曲库的同名条目只有半首（试过一首 200 秒的歌歌词只到 59 秒，
# 结果后半段一直停在最后一行不动），所以要按「覆盖度」再筛一遍。
MIN_COVERAGE = 0.6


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


def rank_lyrics(lyrics: Lyrics, duration: float) -> float | None:
    """通过防串歌门槛后返回 0..1 综合分；None 表示淘汰。"""
    if float(lyrics.match_score or 0.0) < MIN_MATCH:
        return None
    track_duration = float(lyrics.track_duration or 0.0)
    if duration > 1.0 and track_duration > 1.0:
        if abs(track_duration - duration) / duration > 0.08:
            return None
    coverage = _coverage(lyrics.lines, duration)
    if coverage < MIN_COVERAGE:
        return None
    return (
        0.40 * _real_word_ratio(lyrics)
        + 0.18 * _word_boundary_fit(lyrics)
        + 0.16 * coverage
        + 0.14 * min(1.0, len(lyrics.lines) / 40.0)
        + 0.12 * float(lyrics.match_score or 0.0)
    )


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
        doc.match_score = 1.0
        result = Lyrics.from_doc(doc, title, artist)
        result.track_key = track_key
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
            doc.match_score = 1.0
            lyrics = Lyrics.from_doc(doc, title, artist)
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
        score = rank_lyrics(lyrics, duration)
        if score is None:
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
                "rank": score,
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
    results.sort(key=lambda item: item["rank"], reverse=True)
    return results[:limit]


def _ranked_candidates(
    candidates: list[Lyrics], duration: float
) -> list[tuple[float, Lyrics]]:
    ranked: list[tuple[float, Lyrics]] = []
    for lyrics in candidates:
        score = rank_lyrics(lyrics, duration)
        if score is None:
            _lyric_log(
                f"淘汰 provider={lyrics.provider or '-'} "
                f"source={lyrics.source or '-'} lines={len(lyrics.lines)} "
                f"words={lyrics.real_word_lines} "
                f"match={float(lyrics.match_score or 0.0):.3f} "
                f"coverage={_coverage(lyrics.lines, duration):.0%} "
                "reason=未过匹配/时长/覆盖门槛"
            )
            continue
        ranked.append((score, lyrics))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked


def fetch_candidates(
    title: str,
    artist: str,
    duration: float = 0.0,
    prefer: str = "",
    song_id: str = "",
    track_key: str = "",
    budget: float = ONE_SHOT_BUDGET,
) -> list[Lyrics]:
    """并行收齐各源候选；到硬预算或满足提前收工条件即返回。"""
    title = clean_title(title) or (title or "")
    artist = clean_title(artist) or (artist or "")
    variant = is_variant_title(title)
    if not title:
        return []

    from . import amll, netease_yrc
    from .lyricdoc import validate
    from .local_lyrics import find_local_doc
    from .sources import kugou as kugou_source
    from .sources import netease as netease_source

    queries: list[str] = []
    if artist:
        queries.append(f"{title} {artist}".strip())
    if title:
        queries.append(title)
    queries = list(dict.fromkeys(query for query in queries if query))

    providers = list(_PROVIDERS)
    if variant:
        providers = [item for item in providers if item[0] == prefer][:1]
        if not providers:
            _lyric_log(
                f"被拒 title={title!r} reason=版本标题但没有同平台歌词源"
            )
            return []

    def search_task(
        key: str,
        search,
        query: str,
        try_krc: bool = False,
    ) -> Lyrics | None:
        candidates = search(query)
        best: tuple[float, dict] | None = None
        for candidate in candidates or []:
            score = score_candidate(candidate, title, artist, duration)
            if best is None or score > best[0]:
                best = (score, candidate)
        if best is None or best[0] <= 0.0:
            return None
        if try_krc and key == "kugou":
            doc = kugou_source.fetch_doc_from_search_candidate(
                best[1],
                title,
                artist,
                duration,
                track_key or f"{title}|{artist}",
                best[0],
            )
            if doc is not None and validate(doc, duration)[0]:
                result = Lyrics.from_doc(doc, title, artist)
                result.track_key = track_key or f"{title}|{artist}"
                result.track_duration = float(duration or 0.0)
                return result
        outcome = _try_candidate((best[0], key, best[1]), title, artist, duration)
        return outcome[1] if outcome is not None else None

    def doc_task(factory, *, forced_score: float | None = None) -> Lyrics | None:
        doc = factory()
        if doc is None or not validate(doc, duration)[0]:
            return None
        if forced_score is not None:
            doc.match_score = float(forced_score)
        result = Lyrics.from_doc(doc, title, artist)
        result.track_key = track_key or f"{title}|{artist}"
        result.track_duration = float(duration or 0.0)
        return result

    def netease_native() -> Lyrics | None:
        doc = None
        try:
            doc = netease_yrc.get(song_id)
        except Exception:  # noqa: BLE001
            doc = None
        if doc is None:
            doc = netease_source.fetch_doc(song_id, track_key or song_id)
        if doc is None or not validate(doc, duration)[0]:
            return None
        doc.match_score = 1.0
        result = Lyrics.from_doc(doc, title, artist)
        result.track_key = track_key or song_id
        result.track_duration = float(duration or 0.0)
        return result

    def lrclib_task() -> Lyrics | None:
        entry = _search_lrclib_entry(title, artist, duration)
        if entry is None:
            return None
        raw, score = entry
        lines = parse_lrc(raw, title, duration, artist)
        if not lines:
            return None
        result = Lyrics(
            lines=lines,
            source="LRCLIB",
            title=title,
            artist=artist,
            provider="lrclib",
            track_key=track_key or f"{title}|{artist}",
            match_score=float(score),
            track_duration=float(duration or 0.0),
        )
        result.to_doc()
        return result

    started = time.monotonic()
    deadline = started + max(0.05, float(budget)) + ONE_SHOT_GRACE
    tasks: dict[str, tuple] = {}
    for key, _label, search, _resolver in providers:
        for index, query in enumerate(queries):
            suffix = "full" if index == 0 else "title"
            tasks[f"search:{key}:{suffix}"] = (
                search_task,
                key,
                search,
                query,
                key == "kugou" and index == 0,
            )

    platform = {"netease": "ncm", "qq": "qq"}.get(prefer, "ncm")
    trusted_id = bool(song_id and prefer in ("netease", "qq"))
    if not variant or prefer == "kugou":
        tasks["krc"] = (
            doc_task,
            lambda: kugou_source.fetch_doc(
                title,
                artist,
                duration,
                track_key or f"{title}|{artist}",
            ),
        )
    if not variant or prefer in ("netease", "qq"):
        tasks["amll"] = (
            doc_task,
            lambda: amll.fetch_doc(
                platform,
                title,
                artist,
                duration,
                track_key or f"{title}|{artist}",
                known_id=song_id,
                trusted_id=trusted_id,
            ),
        )
    if prefer == "netease" and song_id:
        tasks["netease-native"] = (netease_native,)
    if not variant:
        tasks["local"] = (
            doc_task,
            lambda: find_local_doc(
                title,
                artist,
                duration,
                track_key or f"{title}|{artist}",
            ),
        )
        tasks["lrclib"] = (lrclib_task,)

    executor = ThreadPoolExecutor(
        max_workers=max(1, len(tasks)),
        thread_name_prefix="lyric-one-shot",
    )
    futures = {
        executor.submit(*task): name
        for name, task in tasks.items()
    }
    pending = set(futures)
    candidates: list[Lyrics] = []
    seen: set[tuple] = set()
    stop_reason = "all-finished"

    def ready(candidate: Lyrics) -> bool:
        return (
            candidate.real_word_lines > 0
            and float(candidate.match_score or 0.0) >= 0.95
            and _real_word_ratio(candidate) >= 0.90
            and _coverage(candidate.lines, duration) >= MIN_COVERAGE
        )

    try:
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                stop_reason = "budget"
                break
            done, pending = wait(
                pending,
                timeout=remaining,
                return_when=FIRST_COMPLETED,
            )
            if not done:
                continue
            for future in done:
                name = futures[future]
                elapsed = time.monotonic() - started
                try:
                    candidate = future.result()
                    error = ""
                except Exception as exc:  # noqa: BLE001
                    candidate = None
                    error = f" error={type(exc).__name__}: {exc}"
                if candidate is None or not candidate.lines:
                    _lyric_log(
                        f"链路={name} elapsed={elapsed:.2f}s hit=no{error}"
                    )
                    continue
                signature = (
                    candidate.provider,
                    candidate.source,
                    normalize(candidate.title),
                    int(round(candidate.track_duration or duration or 0.0)),
                    len(candidate.lines),
                    round(candidate.lines[0].time, 2),
                    normalize(candidate.lines[0].text),
                )
                _lyric_log(
                    f"链路={name} elapsed={elapsed:.2f}s hit=yes "
                    f"lines={len(candidate.lines)} "
                    f"words={candidate.real_word_lines} "
                    f"match={float(candidate.match_score or 0.0):.3f}"
                )
                if signature not in seen:
                    seen.add(signature)
                    candidates.append(candidate)
            if any(ready(candidate) for candidate in candidates):
                stop_reason = "early"
                break
    finally:
        if pending:
            for future in pending:
                future.cancel()
                name = futures[future]
                _lyric_log(
                    f"链路={name} elapsed={time.monotonic() - started:.2f}s "
                    f"hit=no cut={stop_reason}"
                )
        executor.shutdown(wait=False, cancel_futures=True)

    _lyric_log(
        f"收工 track={track_key or f'{title}|{artist}'} "
        f"elapsed={time.monotonic() - started:.2f}s candidates={len(candidates)} "
        f"reason={stop_reason}"
    )
    return candidates


def fetch(
    title: str, artist: str, duration: float = 0.0, prefer: str = ""
) -> Lyrics:
    """兼容调用：取一次性候选，并按统一评分选一份。"""
    cleaned_title = clean_title(title) or (title or "")
    cleaned_artist = clean_title(artist) or (artist or "")
    candidates = fetch_candidates(
        cleaned_title,
        cleaned_artist,
        duration,
        prefer,
    )
    ranked = _ranked_candidates(candidates, duration)
    if ranked:
        score, winner = ranked[0]
        _lyric_log(
            f"入选 provider={winner.provider or '-'} source={winner.source or '-'} "
            f"lines={len(winner.lines)} words={winner.real_word_lines} "
            f"match={float(winner.match_score or 0.0):.3f} "
            f"rank={score:.3f} reason=一次性候选综合评分"
        )
        return winner
    _lyric_log(
        f"被拒 title={cleaned_title!r} reason=没有通过统一评分的候选"
    )
    return Lyrics(
        lines=[],
        source="",
        title=cleaned_title,
        artist=cleaned_artist,
    )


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


def fetch_enhanced(
    title: str,
    artist: str,
    duration: float = 0.0,
    prefer: str = "",
    track_key: str = "",
    song_id: str = "",
    lock: dict | None = None,
) -> Lyrics:
    """收齐全部候选后统一选优，整个请求只交付一次。"""
    cleaned_title = clean_title(title) or title
    cleaned_artist = clean_title(artist) or artist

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

    candidates = fetch_candidates(
        cleaned_title,
        cleaned_artist,
        duration,
        prefer=prefer,
        song_id=song_id,
        track_key=track_key,
    )
    for candidate in candidates:
        candidate.track_key = track_key or candidate.track_key
    ranked = _ranked_candidates(candidates, duration)
    result = Lyrics(
        lines=[],
        source="",
        title=cleaned_title,
        artist=cleaned_artist,
        track_key=track_key,
    )
    if ranked:
        score, chosen = ranked[0]
        _lyric_log(
            f"入选 provider={chosen.provider or '-'} track={track_key} "
            f"lines={len(chosen.lines)} words={chosen.real_word_lines} "
            f"coverage={_real_word_ratio(chosen):.0%} "
            f"boundary={_word_boundary_fit(chosen):.2f} "
            f"match={float(chosen.match_score or 0.0):.3f} "
            f"rank={score:.3f} reason=一次性候选综合评分"
        )
        result = chosen
    else:
        _lyric_log(
            f"被拒 title={cleaned_title!r} reason=没有通过统一评分的候选"
        )
    return result
