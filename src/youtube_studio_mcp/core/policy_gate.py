"""Policy gate: the only place that decides whether a mutation may run.

Rules:
- one channel: anything outside YOUTUBE_CHANNEL_ID is rejected; no channel configured -> everything rejected;
- long-form (> 180 s, or duration unknown) never becomes public — not by request, rollback, schedule or playlist —
  unless the user started the server with YTS_ALLOW_PUBLIC_LONGFORM=1;
- whatever may become public does so only with confirm_public=True AND a fresh dry-run preview of the same change;
- deleting videos is blocked;
- Studio saves need confirmation + preview, like going public.
The gate is pure: callers pass facts in, get a Decision out. Token bookkeeping lives in the store.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

SHORT_MAX_SECONDS = 180
PRIVACY = ('private', 'unlisted', 'public')


class Verdict(str, Enum):
    ALLOW = 'ALLOW'
    NEEDS_CONFIRMATION = 'NEEDS_CONFIRMATION'  # human-in-the-loop: dry-run preview first, then explicit confirm
    BLOCK = 'BLOCK'


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW

    def as_dict(self) -> dict[str, str]:
        return {'verdict': self.verdict.value, 'reason': self.reason}


@dataclass(frozen=True)
class VideoFacts:
    video_id: str
    channel_id: str
    duration_s: int | None  # None while processing / unknown -> treated as long-form
    privacy: str
    title: str = ''

    @property
    def is_short(self) -> bool:
        return self.duration_s is not None and 0 < self.duration_s <= SHORT_MAX_SECONDS

    @property
    def kind(self) -> str:
        return 'short' if self.is_short else 'long-form'


class PolicyError(Exception):
    def __init__(self, decision: Decision):
        super().__init__(f'{decision.verdict.value}: {decision.reason}')
        self.decision = decision


def allow(reason: str = 'ok') -> Decision:
    return Decision(Verdict.ALLOW, reason)


def block(reason: str) -> Decision:
    return Decision(Verdict.BLOCK, reason)


def confirm(reason: str) -> Decision:
    return Decision(Verdict.NEEDS_CONFIRMATION, reason)


class PolicyGate:
    def __init__(self, channel_id: str | None, allow_public_longform: bool = False):
        self.channel_id = channel_id
        self.allow_public_longform = allow_public_longform

    def check_channel(self, channel_id: str | None) -> Decision:
        if not self.channel_id:
            return block('YOUTUBE_CHANNEL_ID is not configured: every operation is refused until it is set')
        if channel_id != self.channel_id:
            return block(f'channel {channel_id!r} is not the configured channel {self.channel_id}')
        return allow()

    def check_edit(self, video: VideoFacts) -> Decision:
        """Metadata, chapters, thumbnail, captions, playlists membership on our own video (draft or uploaded)."""
        return self.check_channel(video.channel_id)

    def check_metadata_fields(self, fields: set[str]) -> Decision:
        forbidden = fields & {'privacyStatus', 'privacy', 'publishAt', 'status'}
        if forbidden:
            return block(f'visibility/schedule cannot change through metadata ({", ".join(sorted(forbidden))}); '
                         'use set_video_visibility')
        return allow()

    def check_visibility(self, video: VideoFacts, target: str, *, confirm_public: bool = False,
                         preview_ok: bool = False) -> Decision:
        ch = self.check_channel(video.channel_id)
        if not ch.allowed:
            return ch
        if target not in PRIVACY:
            return block(f'unknown privacy {target!r}')
        if target != 'public':
            return allow(f'{target} is autonomous')
        if not video.is_short and (video.duration_s is None or not self.allow_public_longform):
            why = 'duration unknown (still processing?)' if video.duration_s is None else f'{video.duration_s} s'
            return block(f'long-form video ({why}) is never made public here: unlisted or private only')
        if not confirm_public:
            return confirm('going public needs a human: run dry_run=true, show the preview to the user, '
                           'then call again with confirm_public=true and the preview_token')
        if not preview_ok:
            return confirm('confirm_public=true needs a valid preview_token from a dry run of this exact change '
                           '(single use, 30 min)')
        return allow('public visibility confirmed by a human after dry-run preview')

    def check_playlist_add(self, video: VideoFacts, playlist_privacy: str, playlist_channel: str | None) -> Decision:
        for d in (self.check_channel(video.channel_id), self.check_channel(playlist_channel)):
            if not d.allowed:
                return d
        if playlist_privacy == 'public' and video.privacy != 'public':
            return block('a public playlist would expose this non-public video; use an unlisted/private playlist')
        return allow()

    def check_playlist_create(self, privacy: str) -> Decision:
        if privacy not in ('private', 'unlisted'):
            return block('new playlists are private or unlisted; a public playlist is a human decision in Studio')
        return allow()

    def check_delete(self, video: VideoFacts | None = None) -> Decision:
        return block('delete_video is disabled: deleting is irreversible and stays a manual action in YouTube Studio')

    def check_studio_save(self, video: VideoFacts, *, confirm_flag: bool, preview_ok: bool) -> Decision:
        ch = self.check_channel(video.channel_id)
        if not ch.allowed:
            return ch
        if not (confirm_flag and preview_ok):
            return confirm('a cut, blur, card or end screen saved in Studio cannot be undone (YouTube Help 16564646): '
                           'run mode=rehearse, show the screenshot to the user, then mode=apply with confirm=true '
                           'and the preview_token')
        return allow('Studio save confirmed by a human after rehearsal')
