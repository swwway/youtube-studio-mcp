"""Metadata rules: durations, timestamps, chapters, YouTube field limits, rule-based SEO audit (no API, no LLM)."""
from __future__ import annotations

import re
from typing import Any

ISO_DUR = re.compile(r'P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$')
TS = r'(?:\d{1,2}:)?\d{1,2}:\d{2}'
CHAPTER_LINE = re.compile(rf'^\s*[\(\[]?({TS})[\)\]]?\s*(?:[-–—:|•]\s*)?(\S.*?)\s*$')
CHAPTER_HEADINGS = re.compile(r'^\s*(таймкоды|тайм-коды|содержание|главы|chapters|timestamps|timecodes)\s*:?\s*$', re.I)
HASHTAG = re.compile(r'(?<![\w#])#[\wЀ-ӿ]+')

TITLE_MAX = 100
DESCRIPTION_MAX_BYTES = 5000
TAGS_MAX_CHARS = 500
CHAPTER_MIN_S = 10
CHAPTERS_MIN = 3


def parse_duration(iso: str | None) -> int | None:
    """ISO 8601 duration -> seconds; None/P0D (still processing) -> None."""
    m = ISO_DUR.match(iso or '')
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    total = d * 86400 + h * 3600 + mi * 60 + s
    return total or None


def parse_ts(ts: str) -> int:
    parts = [int(p) for p in ts.strip().split(':')]
    if not 2 <= len(parts) <= 3 or any(p < 0 for p in parts) or parts[-1] >= 60 or (len(parts) == 3 and parts[1] >= 60):
        raise ValueError(f'bad timestamp {ts!r}: use M:SS or H:MM:SS')
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def fmt_ts(sec: int, force_hours: bool = False) -> str:
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h or force_hours else f'{m}:{s:02d}'


def _chapter(line: str) -> tuple[int, str] | None:
    m = CHAPTER_LINE.match(line)
    try:
        return (parse_ts(m.group(1)), m.group(2)) if m else None
    except ValueError:  # «4:99 ...»
        return None


def chapter_lines(lines: list[str]) -> dict[int, tuple[int, str]]:
    """Line number -> chapter. A lone «19:00 the stream starts» is not one: a list starts at 0:00 or has 3 lines or more.
    Text ends a list; an empty line ends it too, unless every chapter stands apart."""
    sections: list[list[list[int]]] = [[[]]]
    found = {i: c for i, c in enumerate(map(_chapter, lines)) if c}
    for i, line in enumerate(lines):
        if i in found:
            sections[-1][-1].append(i)
        elif line.strip():
            sections.append([[]])
        elif sections[-1][-1]:
            sections[-1].append([])
    out: dict[int, tuple[int, str]] = {}
    for section in sections:
        groups = [g for g in section if g]
        if len(groups) >= CHAPTERS_MIN and all(len(g) == 1 for g in groups):
            groups = [[g[0] for g in groups]]
        for g in groups:
            if len(g) >= CHAPTERS_MIN or found[g[0]][0] == 0:
                out |= {i: found[i] for i in g}
    return out


def extract_chapters(description: str) -> list[tuple[int, str]]:
    return list(chapter_lines((description or '').splitlines()).values())


SRT_TIME = re.compile(r'(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})')


def parse_srt(text: str) -> list[tuple[float, float, str]]:
    """SRT -> [(start_s, end_s, text)]; YouTube's auto track has overlapping cues, kept as they come."""
    out = []
    for block in re.split(r'\r?\n\s*\r?\n', (text or '').strip()):
        lines = block.splitlines()
        for i, line in enumerate(lines):
            m = SRT_TIME.search(line)
            if m:
                g = [int(x) for x in m.groups()]
                start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
                end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
                words = ' '.join(s.strip() for s in lines[i + 1:] if s.strip())
                if words:
                    out.append((start, end, words))
                break
    return out


def validate_chapters(chapters: list[tuple[int, str]], duration_s: int | None) -> list[str]:
    """YouTube's chapter rules: first at 0:00, >= 3 chapters, ascending, each >= 10 s, inside the video."""
    errs = []
    if len(chapters) < 3:
        errs.append('need at least 3 chapters')
    if chapters and chapters[0][0] != 0:
        errs.append('first chapter must start at 0:00')
    for (a, ta), (b, tb) in zip(chapters, chapters[1:]):
        if b <= a:
            errs.append(f'not ascending: {fmt_ts(a)} "{ta}" -> {fmt_ts(b)} "{tb}"')
        elif b - a < CHAPTER_MIN_S:
            errs.append(f'chapter "{ta}" shorter than {CHAPTER_MIN_S} s')
    if duration_s and chapters:
        last, title = chapters[-1]
        if last >= duration_s:
            errs.append(f'chapter "{title}" starts after the end of the video ({fmt_ts(duration_s)})')
        elif duration_s - last < CHAPTER_MIN_S:
            errs.append(f'last chapter "{title}" shorter than {CHAPTER_MIN_S} s')
    for _, t in chapters:
        if not t.strip():
            errs.append('empty chapter title')
        if '<' in t or '>' in t:
            errs.append(f'chapter title has < or >: "{t}"')
    return errs


def shift_chapters(chapters: list[tuple[int, str]], cuts: list[tuple[float, float]],
                   duration_s: int) -> tuple[list[tuple[int, str]], list[str]]:
    """Chapter times after Studio removed the cuts [start, end): YouTube does not move description timestamps.
    A chapter left shorter than 10 s is dropped and its seconds join the chapter before it; the first chapter keeps
    0:00. Returns (chapters, dropped titles)."""
    def moved(t: int) -> int:
        return round(t - sum(max(0, min(e, t) - s) for s, e in cuts))
    new_end = moved(duration_s)
    kept: list[tuple[int, str]] = []
    dropped: list[str] = []
    for t, title in ((moved(t), title) for t, title in chapters):
        while kept and t - kept[-1][0] < CHAPTER_MIN_S:
            prev_t, prev_title = kept.pop()
            dropped.append(prev_title)
            if not kept:
                t = prev_t
        kept.append((t, title))
    while len(kept) > 1 and new_end - kept[-1][0] < CHAPTER_MIN_S:
        dropped.append(kept.pop()[1])
    return kept, dropped


def render_chapters(chapters: list[tuple[int, str]], duration_s: int | None) -> str:
    hours = bool(duration_s and duration_s >= 3600)
    return '\n'.join(f'{fmt_ts(s, hours)} {t.strip()}' for s, t in chapters)


def replace_chapters(description: str, chapters: list[tuple[int, str]], duration_s: int | None,
                     heading: str = 'Chapters:') -> str:
    """Drop existing timestamp lines and the heading above them; put the new block after the first paragraph."""
    heading = heading.strip()
    kept: list[str] = []
    lines = (description or '').splitlines()
    old = chapter_lines(lines)
    for i, ln in enumerate(lines):
        if i not in old:
            kept.append(ln)
            continue
        above = next((i for i in reversed(range(len(kept))) if kept[i].strip()), None)
        if above is not None and (CHAPTER_HEADINGS.match(kept[above]) or kept[above].strip() == heading):
            del kept[above]
    text = re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()
    block = (heading + '\n' if heading else '') + render_chapters(chapters, duration_s)
    if not text:
        return block
    head, sep, tail = text.partition('\n\n')
    return f'{head}\n\n{block}' + (f'\n\n{tail}' if sep else '')


def tags_length(tags: list[str]) -> int:
    """YouTube counts a tag with spaces as wrapped in quotes, plus commas between tags."""
    return sum(len(t) + (2 if ' ' in t else 0) for t in tags) + max(len(tags) - 1, 0)


def validate_snippet(title: str, description: str, tags: list[str]) -> list[str]:
    errs = []
    if not title.strip():
        errs.append('title is empty')
    if len(title) > TITLE_MAX:
        errs.append(f'title is {len(title)} chars (max {TITLE_MAX})')
    if len(description.encode('utf-8')) > DESCRIPTION_MAX_BYTES:
        errs.append(f'description is {len(description.encode("utf-8"))} bytes (max {DESCRIPTION_MAX_BYTES})')
    for field, val in (('title', title), ('description', description)):
        if '<' in val or '>' in val:
            errs.append(f'{field} contains < or > (YouTube rejects them)')
    if tags_length(tags) > TAGS_MAX_CHARS:
        errs.append(f'tags take {tags_length(tags)} chars (max {TAGS_MAX_CHARS})')
    return errs


CYRILLIC_LANGS = {'ru', 'uk', 'be', 'bg', 'sr', 'mk', 'kk', 'ky', 'tg', 'mn'}


def _cyrillic_share(s: str) -> float:
    letters = re.findall(r'[^\W\d_]', s)
    return sum('Ѐ' <= ch <= 'ӿ' for ch in letters) / len(letters) if letters else 0.0


def _words(s: str) -> set[str]:
    return {w.lower() for w in re.findall(r'[\wЀ-ӿ]{4,}', s)}


def audit(video: dict[str, Any], captions: list[dict[str, Any]] | None = None, *,
          allow_public_longform: bool = False) -> dict[str, Any]:
    """Rule-based audit of one video resource (snippet, status, contentDetails). Score 0-100."""
    sn, st = video.get('snippet', {}), video.get('status', {})
    title, desc, tags = sn.get('title', ''), sn.get('description', ''), sn.get('tags', []) or []
    dur = parse_duration(video.get('contentDetails', {}).get('duration'))
    long_form = not (dur and dur <= 180)
    f: list[dict[str, str]] = []

    def add(sev: str, code: str, msg: str) -> None:
        f.append({'severity': sev, 'code': code, 'message': msg})

    for e in validate_snippet(title, desc, tags):
        add('error', 'limits', e)
    if len(title) < 20:
        add('warn', 'title_short', f'title {len(title)} chars: say what the viewer gets, 40-70 chars')
    elif len(title) > 70:
        add('info', 'title_truncated', f'title {len(title)} chars: search shows ~60-70, front-load the keyword')
    if len(desc) < 200:
        add('warn', 'description_short', f'description {len(desc)} chars: first 2-3 lines must sell the video')
    elif not (_words(title) & _words(desc[:150])):
        add('warn', 'hook_keywords', 'first 150 chars of the description share no keyword with the title')
    chapters = extract_chapters(desc)
    if chapters:
        for e in validate_chapters(chapters, dur):
            add('error', 'chapters', e)
    elif long_form and (dur or 0) >= 600:
        add('warn', 'no_chapters', 'video >= 10 min without chapters: add timestamps from 0:00')
    if not tags:
        add('info', 'no_tags', 'no tags: add 5-15 including misspellings and the channel brand')
    n_hash = len(HASHTAG.findall(desc)) + len(HASHTAG.findall(title))
    if n_hash > 15:
        add('error', 'hashtags', f'{n_hash} hashtags: over 15 and YouTube ignores all of them')
    if not sn.get('defaultLanguage'):
        add('info', 'language', 'defaultLanguage not set')
    if not sn.get('defaultAudioLanguage'):
        add('info', 'audio_language', 'defaultAudioLanguage not set (helps auto-captions and search)')
    if _cyrillic_share(title + ' ' + desc) > 0.6:
        for code, field in (('language_mismatch', 'defaultLanguage'), ('audio_language_mismatch', 'defaultAudioLanguage')):
            val = sn.get(field)
            if val and val.split('-')[0].lower() not in CYRILLIC_LANGS:
                add('warn', code, f'{field} is {val}, but the title and description are Cyrillic: automatic captions '
                                  'are made only in the audio language (YouTube Help 2734796) — set the language actually spoken')
    if captions is not None and not any(c.get('snippet', {}).get('trackKind') != 'asr' for c in captions):
        add('warn', 'captions', 'only auto-generated captions: upload a checked track')
    if long_form and not allow_public_longform:
        if st.get('privacyStatus') == 'public':
            add('info', 'policy_public_longform', 'long-form video is public: this server would not make it public '
                                                  '(YTS_ALLOW_PUBLIC_LONGFORM is off)')
        if st.get('publishAt'):
            add('warn', 'policy_scheduled', f'long-form video is scheduled to go public at {st["publishAt"]}')
    w = {'error': 25, 'warn': 10, 'info': 3}
    score = max(0, 100 - sum(w[x['severity']] for x in f))
    return {'video_id': video.get('id'), 'title': title, 'duration_s': dur, 'kind': 'long-form' if long_form else 'short',
            'privacy': st.get('privacyStatus'), 'score': score, 'chapters_found': len(chapters), 'findings': f,
            'manual_checks': ['custom thumbnail readable at 168x94 px', 'end screen in the last 5-20 s (YouTube Help 6388789)',
                              'chapters show only with level 3 features: studio_session_status(with_features=true)']}
