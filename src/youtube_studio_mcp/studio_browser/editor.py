"""YouTube Studio Editor steps. Selectors were read from the live Studio in December 2026:
ids are language-independent; texts are matched in English and Russian.

Three modes for every operation:
  plan     - validation only, no browser (in the MCP layer);
  rehearse - every step in the browser, verified, screenshot, then the tab closes WITHOUT saving;
  apply    - same steps + Save; the MCP layer allows it only after a human confirmed a rehearsal.
Verified against the live Studio (Russian UI) including Save: trim/cut, blur, end screen, info card.
"""
from __future__ import annotations

import re
from typing import Any

from youtube_studio_mcp.core.seo import fmt_ts
from youtube_studio_mcp.core.timing import after_cuts, fmt_ms, merge_spans, nearest, parse_ms
from youtube_studio_mcp.studio_browser import preview
from youtube_studio_mcp.studio_browser.preview import Clock, aria_time, label_parts, studio_label
from youtube_studio_mcp.studio_browser.session import StudioError, StudioSession

STUDIO = 'https://studio.youtube.com'
SEL = {
    'trim': '#add-trim-icon-button', 'blur': '#add-blur-icon-button', 'endscreen': '#add-endscreen-icon-button',
    'tooltip': 'ytcp-paper-tooltip-placeholder:visible', 'cards': '#add-info-cards-icon-button', 'new_cut': '#new-cut-button', 'approve_cut': '#approve-cut-button',
    # the new cut's two fields are the visible ones; earlier fragments keep hidden fields in the same panel
    'cut_inputs': 'ytve-trim-options-panel ytcp-media-timestamp-input input:visible', 'trim_panel': 'ytve-trim-options-panel',
    'save': 'ytcp-button.ytveControlBarSaveButton button, #save-button',
    'menu_item': 'tp-yt-paper-item:visible', 'dialog': 'tp-yt-paper-dialog:visible',
    'card_search': '#search-yours', 'any_time_input': 'ytcp-media-timestamp-input input:visible',
    'endscreen_start': '#endscreen-timing-input-container ytve-framestamp-input#start-input input',
    # not the playhead field in ytve-toolbar, which takes the same input and changes nothing
    'card_time': 'ytve-info-cards-editor-options-panel ytcp-media-timestamp-input input:visible',
    # Save of a trim/cut opens this dialog; nothing changes until the box is ticked and #apply-button (disabled until
    # then) is clicked. #cancel-button closes it, the video stays as it was.
    'len_dialog_box': 'ytve-save-dialog #confirm-checkbox [role=checkbox]', 'len_dialog_apply': 'ytve-save-dialog #apply-button',
    'len_dialog_cancel': 'ytve-save-dialog #cancel-button', 'open_dialog': 'ytcp-dialog:visible, tp-yt-paper-dialog:visible',
    # a video that already has an end screen or cards shows a pencil on the timeline instead of «+»
    'endscreen_edit': 'ytve-endscreen-editor-timeline #edit-element-icon-button', 'endscreen_row': 'ytve-endscreen-row',
    'endscreen_delete': 'ytve-endscreen-editor-options-panel #delete', 'endscreen_templates': 'ytve-endscreen-template-picker:visible',
    'cards_edit': 'ytve-info-cards-editor-timeline #edit-element-icon-button',
    'cards_add': 'ytve-info-cards-editor-options-panel #add-card-button',
    'cards_panel': 'ytve-info-cards-editor-options-panel',
    'cards_listed': 'ytve-info-cards-editor-options-panel ytcp-icon-button.delete',
}
DISABLED_JS = "e => e.hasAttribute('disabled') || e.getAttribute('aria-disabled') === 'true'"
NOT_READY = re.compile(r'обрабатыва|обработк|processing|недоступ|unavailable|not available|isn.t available', re.I)
PROCESSING = re.compile(r'обрабатыва|обработк|processing', re.I)
FRAGMENT = re.compile(r'(?:Фрагмент|Cut)\s+\d+')
PANELS = {'trim': SEL['trim'], 'blur': SEL['blur'], 'end_screen': SEL['endscreen'], 'cards': SEL['cards']}
PENCILS = {'end_screen': ('endscreen', 'endscreen_edit'), 'cards': ('cards', 'cards_edit')}
EDITOR_WAIT_MS = 90_000
CARDS_MAX = 5


def aria_seconds(label: str | None) -> int | None:
    shown = aria_time(label)
    return shown[0] if shown else None


def plan_cuts(duration_s: int | None, trim_start: str | None = None, trim_end: str | None = None,
              cuts: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """trim_start='0:01:30' removes 0:00-1:30; trim_end='1:28:00.500' removes 1:28:00.5-end; cuts remove middle parts."""
    if not duration_s:
        raise ValueError('video duration unknown (still processing?): cannot plan cuts')
    whole = duration_s * 1000
    segs = []
    if trim_start:
        segs.append((0, parse_ms(trim_start)))
    if trim_end:
        segs.append((parse_ms(trim_end), whole))
    segs += [(parse_ms(c['start']), parse_ms(c['end'])) for c in cuts or []]
    if not segs:
        raise ValueError('nothing to cut: give trim_start, trim_end or cuts')
    for s, e in segs:
        if not 0 <= s < e <= whole:
            raise ValueError(f'cut {fmt_ms(s)}-{fmt_ms(e)} is outside 0:00-{fmt_ts(duration_s)} or empty')
    merged = merge_spans(segs)
    removed = sum(e - s for s, e in merged)
    if whole - removed < 1000:
        raise ValueError('the cuts remove the whole video')
    return {'duration': fmt_ts(duration_s, True), 'cuts': [{'start': fmt_ms(s), 'end': fmt_ms(e), 'start_ms': s, 'end_ms': e,
                                                          'to_end': e == whole} for s, e in merged],
            'removed': fmt_ms(removed), 'result_duration': fmt_ms(whole - removed)}


async def _locked(s: StudioSession, tool: str) -> str | None:
    """None: the tool can be used. Otherwise Studio's own words from the tooltip, '' when it gives none."""
    button = s.page.locator(SEL[tool]).first
    if not await button.count() or not await button.evaluate(DISABLED_JS):
        return None
    try:
        await button.hover(force=True, timeout=3_000)
        await s.page.wait_for_timeout(1_200)
        return ' '.join((await s.page.locator(SEL['tooltip']).last.inner_text(timeout=1_000)).split())
    except Exception:
        return ''


async def open_editor(s: StudioSession, video_id: str, tool: str = 'trim') -> dict[str, Any]:
    await s.goto(f'{STUDIO}/video/{video_id}/editor')
    try:
        await s.page.wait_for_selector(SEL['trim'], state='attached', timeout=EDITOR_WAIT_MS)
    except Exception:
        pass
    if not await s.page.locator(SEL['trim']).count():
        body = await s.page.inner_text('body')
        state = 'processing' if re.search(r'обрабатыва|processing', body, re.I) else 'unavailable'
        if not NOT_READY.search(body):
            state = 'unknown_ui'
        return {'state': state, 'screenshot': await s.screenshot(f'{video_id}-editor-{state}'),
                'hint': 'Editor entry buttons not found: video still processing, editor not available for this video, '
                        'or Studio UI changed (selectors in studio_browser/editor.py)'}
    why = await _locked(s, tool)
    if why is None and tool in ('endscreen', 'cards'):  # Shorts are never trimmed; anything else that locks Trim locks the video
        why = await _locked(s, 'trim')
        why = None if why and 'Shorts' in why else why
    if why is not None:
        state = 'unavailable' if why and not PROCESSING.search(why) else 'processing'
        return {'state': state, 'screenshot': await s.screenshot(f'{video_id}-editor-disabled'),
                'hint': f'Studio does not offer this tool for the video: «{why}». Edit the source file and upload it again'
                        if state == 'unavailable' else 'Editor tools are disabled: Studio is still processing the video or previous edits'}
    s.note('editor ready')
    return {'state': 'ready'}


async def set_label(s: StudioSession, loc: Any, clock: Clock, label: int, what: str, slack: int = 0) -> int:
    """Type a label into a time field and read it back. slack: how many frames less Studio may keep (the end of the video)."""
    text = clock.text(label)
    await s.type_text(loc, text, what)
    got = clock.read(await loc.get_attribute('aria-label'))
    if got is None or not label - slack <= got <= label:
        raise StudioError(f'{what}: Studio shows {got if got is None else clock.text(got)} after typing {text} — stopped before save')
    return got


async def _appears(loc: Any, ms: int) -> bool:
    try:
        await loc.wait_for(state='visible', timeout=ms)
        return True
    except Exception:
        return False


async def _confirm_length_change(s: StudioSession, check: str) -> None:
    """The trim/cut dialog about the new video length: tick, confirm, wait until it closes."""
    box, apply = s.page.locator(SEL['len_dialog_box']), s.page.locator(SEL['len_dialog_apply'])
    await s.click(box, 'tick «cannot be undone»')
    await s.page.wait_for_timeout(800)
    if await box.get_attribute('aria-checked') != 'true' or await apply.evaluate(DISABLED_JS):
        await s.click(s.page.locator(SEL['len_dialog_cancel']), 'cancel length dialog')
        raise StudioError('length dialog: the box did not tick or «Confirm changes» stayed disabled — '
                          'cancelled, nothing saved')
    await s.click(apply, 'confirm changes', allow_save=True)
    try:
        await apply.wait_for(state='hidden', timeout=60_000)
    except Exception:
        shot = await s.screenshot('length-dialog-stuck')
        raise StudioError(f'«Confirm changes» clicked, the dialog did not close in 60 s: result unknown, do not re-run '
                          f'blindly. {check} Screenshot {shot}') from None


async def _saved_evidence(s: StudioSession, text_counts: bool = True) -> list[str]:
    """Read only with no dialog open: the dialog's own text about processing looks like a finished save."""
    ev = []
    if text_counts and PROCESSING.search(await s.page.inner_text('body')):
        ev.append('editor shows processing')
    loc = s.page.locator(SEL['trim']).first  # a disabled Save alone proves nothing: it is disabled with no pending edit
    if await loc.count() and await loc.evaluate(DISABLED_JS):
        ev.append('editor tools locked')
    return ev


CHECK = {
    'cuts': 'First compare the length: get_video_details(fresh=true), or label times in the editor.',
    'blur': 'A blur does not change the length: once the editor is ready again, look with studio_frames(grid=false) inside the area.',
}


async def _save(s: StudioSession, tag: str = '') -> dict[str, Any]:
    """saved=True only on evidence read after every dialog closed; None = confirmed but unproven."""
    check = CHECK.get(tag, 'Open the editor and look before any retry.')
    said_processing = bool(PROCESSING.search(await s.page.inner_text('body')))
    await s.click(SEL['save'], 'save', allow_save=True)
    length_dialog = await _appears(s.page.locator(SEL['len_dialog_apply']), 20_000)  # cuts and blurs
    if length_dialog:
        await _confirm_length_change(s, check)
    else:  # end screens and cards save at once; a generic confirmation if Studio ever shows one
        confirm = s.page.locator(f'{SEL["dialog"]} #confirm-button, ytcp-confirmation-dialog #confirm-button').first
        if await confirm.count():
            await s.click(confirm, 'confirm save', allow_save=True)
    await s.page.wait_for_timeout(5_000)
    shot = await s.screenshot('after-save')
    if await s.page.locator(SEL['open_dialog']).count():
        if not length_dialog:
            raise StudioError(f'a dialog is open after Save and was not confirmed — the tab closes unsaved; screenshot {shot}')
        return {'saved': None, 'after_save_screenshot': shot,
                'warning': f'confirmed, but a dialog is still open. {check}'}
    ev = await _saved_evidence(s, text_counts=not said_processing)
    if tag in CHECK and not length_dialog:  # locked tools alone: the edit may still be pending
        ev = []
    out: dict[str, Any] = {'saved': True if ev else None, 'saved_evidence': ev, 'after_save_screenshot': shot}
    if not ev:
        out['warning'] = f'Save clicked, no sign of saving in Studio. {check}'
    return out


async def _finish(s: StudioSession, video_id: str, tag: str, mode: str) -> dict[str, Any]:
    shot = await s.screenshot(f'{video_id}-{tag}-pre-save')
    out: dict[str, Any] = {'mode': mode, 'pre_save_screenshot': shot}
    save = s.page.locator(SEL['save']).first
    if not await save.count() or await save.evaluate(DISABLED_JS):
        text = re.split(r'Отменить изменения|Discard changes', await s.page.inner_text('body'))[0]
        says = ' '.join(text[-160:].split())  # Studio prints the reason right before «Discard changes»
        raise StudioError(f'Studio keeps «Save» disabled — nothing saved; the page says: «{says}»; screenshot {shot}')
    if mode == 'apply':
        out |= await _save(s, tag)
    else:
        out['saved'] = False
        out['note'] = 'rehearsal: tab closed without saving, the video is unchanged'
    return out


def cut_labels(clock: Clock, c: dict[str, Any]) -> tuple[int, int]:
    """Labels that remove exactly the frames between the two frames which are the nearest to the planned moments."""
    a = clock.label_for(nearest(c['start_ms'] / clock.frame_ms))
    to_end = c.get('to_end') or c['end_ms'] >= clock.length_ms
    b = clock.last_label if to_end else clock.label_for(nearest(c['end_ms'] / clock.frame_ms))
    if b <= a:
        raise StudioError(f'cut {c["start"]}-{c["end"]} is shorter than one frame ({clock.frame_ms:.0f} ms)')
    return a, b


async def run_cuts(s: StudioSession, video_id: str, cuts: list[dict[str, Any]], mode: str, duration_s: int) -> dict[str, Any]:
    await s.page.set_viewport_size(preview.VIEWPORT)
    st = await open_editor(s, video_id)
    if st['state'] != 'ready':
        return st
    clock = await preview.read_clock(s)
    preview.check_length(clock, duration_s)
    labels = merge_spans([await preview.exact(s, clock, lambda c=c: cut_labels(clock, c)) for c in cuts])
    await set_label(s, s.page.locator(preview.PLAYHEAD).first, clock, 0, 'playhead')  # at the end of the video Studio adds no cut
    await s.click(SEL['trim'], 'Trim')
    await s.page.wait_for_selector(SEL['new_cut'], timeout=20_000)
    # latest cut first: whatever timeline Studio shows after a cut, earlier positions stay valid
    for i, (a, b) in enumerate(reversed(labels), 1):
        await s.click(SEL['new_cut'], f'New cut #{i}')
        inputs = s.page.locator(SEL['cut_inputs'])
        await inputs.nth(1).wait_for(timeout=15_000)
        start, end = inputs.nth(0), inputs.nth(1)
        slack = {'start': 0, 'end': 2 if b == clock.last_label else 0}
        cur_end = clock.read(await end.get_attribute('aria-label')) or 0
        # Studio resets a start typed past the current end: then the end goes first
        order = [(end, b, 'end'), (start, a, 'start')] if a >= cur_end else [(start, a, 'start'), (end, b, 'end')]
        for loc, label, what in order:
            await set_label(s, loc, clock, label, f'cut #{i} {what}', slack[what])
        for loc, label, what in ((start, a, 'start'), (end, b, 'end')):
            got = clock.read(await loc.get_attribute('aria-label'))
            if got is None or not label - slack[what] <= got <= label:
                raise StudioError(f'cut #{i} {what} drifted to {got} (expected {label} frames) — stopped before save')
        await s.click(SEL['approve_cut'], f'approve cut #{i}')
        await s.page.wait_for_timeout(1_200)
        n = len(FRAGMENT.findall(await s.page.locator(SEL['trim_panel']).inner_text()))
        if n != i:
            raise StudioError(f'after cut #{i} Studio lists {n} cut(s) — stopped before save')
    exact = [(clock.frame_start(clock.first_frame(a)), clock.length_ms if b == clock.last_label else
              clock.frame_start(clock.first_frame(b))) for a, b in labels]
    joints = [after_cuts(a, exact) for a, b in exact if a > 0 and b < clock.length_ms]
    out = {'clock': clock.describe(), 'cuts_exact': [{'first_removed_frame': fmt_ms(a), 'first_kept_frame': fmt_ms(b)} for a, b in exact],
           'expected_length': fmt_ms(after_cuts(clock.length_ms, exact)),
           'check_at': [fmt_ms(j + d) for j in joints for d in (-clock.frame_ms, 0)]}
    return await _finish(s, video_id, 'cuts', mode) | out


async def _open_existing(s: StudioSession, add: str, edit: str, what: str) -> bool:
    """True when the video already has this element and its panel was opened through the pencil."""
    await s.page.wait_for_timeout(1_500)
    if await s.page.locator(SEL[add]).count():
        return False
    if not await s.page.locator(SEL[edit]).count():
        raise StudioError(f'{what}: neither «+» nor the pencil found (Studio UI changed?) — stopped before save')
    await s.click(SEL[edit], f'{what}: edit existing')
    await s.page.wait_for_timeout(1_500)
    return True


async def _clear_end_screen(s: StudioSession) -> None:
    for _ in range(6):
        if await s.page.locator(SEL['endscreen_templates']).count():
            return
        if not await s.page.locator(SEL['endscreen_delete']).count():
            await s.click(s.page.locator(SEL['endscreen_row']).first, 'select end screen element')
            await s.page.wait_for_timeout(500)
        await s.click(SEL['endscreen_delete'], 'delete end screen element')
        await s.page.wait_for_timeout(900)
    raise StudioError('the old end screen could not be cleared — stopped before save')


async def _card_times(s: StudioSession) -> list[int | None]:
    fields = s.page.locator(SEL['card_time'])
    return [aria_seconds(await fields.nth(i).get_attribute('aria-label')) for i in range(await fields.count())]


async def _open_cards(s: StudioSession) -> list[int | None]:
    """Times of the cards the video already has; their panel stays open. Empty: no cards, the panel is not open."""
    if not await _open_existing(s, 'cards', 'cards_edit', 'Info cards'):
        return []
    times = await _card_times(s)
    listed = await s.page.locator(SEL['cards_listed']).count()
    if not listed or len(times) != listed or None in times:
        raise StudioError(f'the panel lists {listed} card(s) but {len(times)} readable time(s) — stopped before save')
    return times


async def _sorted_cards(s: StudioSession) -> list[int | None]:
    return sorted(await _open_cards(s), key=lambda t: t or 0)


async def _end_screen_rows(s: StudioSession) -> list[str]:
    rows: list[str] = []
    for _ in range(8):
        await s.page.wait_for_timeout(1_000)
        rows = sorted(t.strip() for t in await s.page.locator(SEL['endscreen_row']).all_inner_texts())
        if rows and not any(t.endswith('...') for t in rows):  # titles load after the rows
            break
    return rows


async def _prove_saved(s: StudioSession, video_id: str, out: dict[str, Any], what: str, read: Any, want: list[Any],
                       before: list[Any]) -> None:
    """End screens and cards start no processing: the proof is what a reopened editor shows. Save is already clicked
    here, so nothing may raise: the caller would read «nothing saved»."""
    out.pop('warning', None)
    out['saved'] = None
    try:
        got = await read(s) if (await open_editor(s, video_id, 'cards'))['state'] == 'ready' else None
    except Exception as e:
        out['saved_evidence'] = []
        out['warning'] = (f'Save was clicked, but the {what} could not be read back ({type(e).__name__}: {str(e)[:200]}): '
                          'open the editor and look before any retry')
        return
    if got == want == before:
        out['saved_evidence'] = []
        out['warning'] = (f'Save was clicked; the {what} have the same names as before, so reading them back proves '
                          'nothing: compare positions and times in the editor')
        return
    out['saved'] = True if got == want else None
    out['saved_evidence'] = [f'reopened editor shows {what} {got}, expected {want}']
    if got != want:
        out['warning'] = f'saving not proven: open the editor and look at the {what} before any retry'


async def run_end_screen(s: StudioSession, video_id: str, template_index: int, mode: str) -> dict[str, Any]:
    st = await open_editor(s, video_id, 'endscreen')
    if st['state'] != 'ready':
        return st
    replaces = await _open_existing(s, 'endscreen', 'endscreen_edit', 'End screen')
    before = await _end_screen_rows(s) if replaces else []
    if replaces:
        await _clear_end_screen(s)
    else:
        await s.click(SEL['endscreen'], 'End screen')
        item = s.page.locator(SEL['menu_item'], has_text=re.compile(r'^\s*(Применить шаблон|Apply template|Use template)\s*$'))
        await s.click(item.first, 'Apply template')
    caps = s.page.locator(SEL['endscreen_templates']).get_by_text(re.compile(r'^\s*\d+\s*(видео|video)|кнопка|button', re.I))
    await caps.first.wait_for(timeout=15_000)
    count = await caps.count()
    if not 0 <= template_index < count:
        raise StudioError(f'template_index {template_index}: Studio shows {count} templates')
    label = (await caps.nth(template_index).inner_text()).strip()
    await s.click(caps.nth(template_index), f'template #{template_index} "{label}"')
    try:
        await s.page.locator(SEL['endscreen_start']).first.wait_for(timeout=15_000)
    except Exception:
        raise StudioError('template applied but no element time range appeared — stopped before save') from None
    elements = await _end_screen_rows(s)
    if not elements:
        raise StudioError('template applied but no end screen elements listed — stopped before save')
    s.note(f'end screen elements: {elements}')
    starts_at = await s.page.locator(SEL['endscreen_start']).first.input_value()
    out = await _finish(s, video_id, 'endscreen', mode)
    if mode == 'apply':
        await _prove_saved(s, video_id, out, 'end screen elements', _end_screen_rows, elements, before)
    return out | {'template': label, 'elements': elements, 'starts_at': starts_at, 'replaces_existing': replaces}


async def _pick_video(dialog: Any, title: str) -> Any:
    """The card of this very video. A card shows its title and nothing else, and a search for «Intro» also finds «Intro 2»."""
    want = ' '.join(title.split())
    cards = dialog.locator('ytcp-entity-card').filter(has_text=want[:40])
    same = [i for i in range(await cards.count()) if ' '.join((await cards.nth(i).inner_text()).split()) == want]
    if len(same) != 1:
        raise StudioError(f'{len(same)} videos titled "{want}" in the card picker, expected one — stopped before save')
    return cards.nth(same[0])


async def run_card(s: StudioSession, video_id: str, card_title: str, at_s: int, mode: str) -> dict[str, Any]:
    st = await open_editor(s, video_id, 'cards')
    if st['state'] != 'ready':
        return st
    before = await _open_cards(s)
    if len(before) >= CARDS_MAX:
        raise StudioError(f'the video already has {len(before)} info cards, YouTube allows {CARDS_MAX}')
    if at_s in before:
        raise StudioError(f'the video already has an info card at {fmt_ts(at_s, True)}: choose another time')
    await s.click(SEL['cards_add'] if before else SEL['cards'], 'Info cards')
    await s.click(s.page.locator(SEL['menu_item'], has_text=re.compile(r'^\s*(Видео|Video)\s*$')).first, 'Video card')
    dlg = s.page.locator(SEL['dialog']).last
    await dlg.locator(SEL['card_search']).wait_for(timeout=15_000)
    await s.type_text(dlg.locator(SEL['card_search']), card_title[:60], 'card search')
    await s.page.wait_for_timeout(2_500)
    await s.click(await _pick_video(dlg, card_title), f'pick "{card_title[:40]}"', content=True)
    await s.page.wait_for_timeout(2_000)
    panel = ' '.join((await s.page.locator(SEL['cards_panel']).first.inner_text()).split())
    if ' '.join(card_title.split()) not in panel:
        raise StudioError(f'the card does not show the video "{card_title}" — stopped before save')
    now = await _card_times(s)
    fresh = [i for i, t in enumerate(now) if now.count(t) > before.count(t)]
    if len(now) != len(before) + 1 or not fresh:
        raise StudioError(f'expected {len(before) + 1} card time field(s), found {len(now)} (Studio UI changed?) — stopped before save')
    if len(fresh) > 1:
        raise StudioError(f'the new card stands at {now[fresh[0]]} s, where another card already is: which one to move is unknown '
                          '— stopped before save')
    field = s.page.locator(SEL['card_time']).nth(fresh[0])
    label = await field.get_attribute('aria-label')
    await s.type_text(field, studio_label(at_s, parts=label_parts(label)), 'card time')
    want = sorted([*before, at_s])
    now = await _card_times(s)  # Studio may reorder the cards by time
    if sorted(-1 if t is None else t for t in now) != want:
        raise StudioError(f'card times are {now} s, expected {want} s — stopped before save')
    out = await _finish(s, video_id, 'card', mode)
    if mode == 'apply':
        await _prove_saved(s, video_id, out, 'info card times', _sorted_cards, want, sorted(before))
    return out | {'card_video': card_title, 'at': fmt_ts(at_s, True), 'cards_before': len(before)}


async def open_panel(s: StudioSession, video_id: str, panel: str) -> dict[str, Any]:
    st = await open_editor(s, video_id, {'end_screen': 'endscreen'}.get(panel, panel if panel in PANELS else 'trim'))
    if st['state'] == 'ready' and panel in PANELS:
        if panel not in PENCILS or not await _open_existing(s, *PENCILS[panel], panel):
            await s.click(PANELS[panel], panel)
        await s.page.wait_for_timeout(1_500)
    return st | {'screenshot': await s.screenshot(f'{video_id}-{panel}')}
