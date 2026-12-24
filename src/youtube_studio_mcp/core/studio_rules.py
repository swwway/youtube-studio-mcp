"""Studio Editor eligibility, from YouTube Help: trim/cut 9057455, end screens 6388789, info cards 6140493.
Pure functions, no network."""
from __future__ import annotations

from typing import Any

from youtube_studio_mcp.core.seo import parse_duration

EDITOR_MAX_S = 6 * 3600  # trim, cut and audio: videos shorter than 6 hours
VIEWS_SAVE_LOCK = 100_000  # unedited video over 100k views: saving may be refused outside the Partner Program
END_SCREEN_MIN_S = 25


def editor_checks(video: dict[str, Any], kind: str) -> tuple[list[str], list[str]]:
    """(errors, warnings) for kind = cuts | blur | end_screen | card. Errors: Studio would refuse or viewers never see it."""
    st, stats = video.get('status', {}), video.get('statistics', {})
    dur = parse_duration(video.get('contentDetails', {}).get('duration'))
    errors: list[str] = []
    warnings: list[str] = []
    if kind in ('cuts', 'blur'):
        if dur and dur >= EDITOR_MAX_S:
            errors.append('trim, cut and blur work only on videos shorter than 6 hours (YouTube Help 9057455)')
        if int(stats.get('viewCount') or 0) > VIEWS_SAVE_LOCK:
            warnings.append('over 100 000 views: Studio may refuse to save the edit unless the channel is in the '
                            'Partner Program (YouTube Help 9057455)')
    if kind in ('end_screen', 'card') and st.get('madeForKids'):
        errors.append(f'{kind.replace("_", " ")}s are not available on videos made for kids (YouTube Help 6388789, 6140493)')
    if kind == 'end_screen' and (not dur or dur < END_SCREEN_MIN_S):
        errors.append('end screens need a video of at least 25 s (YouTube Help 6388789)')
    return errors, warnings


def card_target_problem(target: dict[str, Any]) -> str | None:
    privacy = target.get('status', {}).get('privacyStatus')
    if privacy != 'public':
        return (f'info cards link only to public videos (YouTube Help 6140493); the target is {privacy}. '
                'An end screen can show an unlisted video')
    return None
