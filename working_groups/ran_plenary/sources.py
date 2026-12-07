"""Select, revalidate and stage one coherent timeplan/agenda input bundle."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

from shared import meeting_folders, meeting_turn, notices, remote_files
from shared.remote_files import client, fetch_file
from shared.portal_meetings import TB_IDS, get_meetings, timezone_reference

from .document import FILE, FORMATS

CONFIG_PATH = Path('working_groups/ran_plenary/config.json')
DOWNLOADS = Path('downloads/ran-plenary')
OUTPUT = Path('docs/ran-plenary')
CACHE = Path('.cache/ran-plenary')
TRANSFER = Path('.ci/transfers/ran-plenary')
DEFAULTS = {
    'chair_url': 'https://www.3gpp.org/ftp/Meetings_3GPP_SYNC/RAN/Inbox/Chair/',
    # The meeting folder keeps agenda.csv; the sync copy is emptied at some
    # point after the meeting, so it is only the fallback. The folder is found
    # from the timeplan's meeting number (shared/meeting_folders.py) and
    # recorded in meeting_specific by each run (do not edit);
    # meeting_specific_override (.../TSG_RAN/TSGR_113/) is set by hand and wins.
    'archive_url': 'https://www.3gpp.org/ftp/tsg_ran/TSG_RAN/',
    'meeting_specific': [],
    'meeting_specific_override': [],
    'agenda_url': 'https://www.3gpp.org/ftp/Meetings_3GPP_SYNC/RAN/Agenda/agenda.csv',
    'model': 'gemini-3.8-flash',
    'local_agenda': None,
    'meetings': {},
}


FOLDER_KEYS = ('meeting_specific', 'meeting_specific_override')


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)


def load_config() -> dict:
    cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    unknown = set(cfg) - set(DEFAULTS)
    if unknown:
        raise ValueError(f'Unknown RAN P configuration: {sorted(unknown)}')
    result = {**DEFAULTS, **cfg}
    for name in ('chair_url', 'agenda_url', 'archive_url'):
        if urlparse(result[name]).scheme not in ('http', 'https'):
            raise ValueError(f'{name} must be an HTTP URL')
    for name in FOLDER_KEYS:
        if (not isinstance(result[name], list)
                or any(not isinstance(url, str) or urlparse(url).scheme not in ('http', 'https')
                       or not meeting_folders.overrides('ran-plenary', [url])
                       for url in result[name])):
            raise ValueError(f'{name} must list RAN meeting folder URLs such as .../TSGR_113/')
    if not isinstance(result['meetings'], dict):
        raise ValueError('meetings must be a dictionary keyed by meeting number')
    return result


def config_hash(cfg):
    # Where agenda.csv is found does not change how it is read.
    return digest(json.dumps({k: v for k, v in cfg.items() if k not in FOLDER_KEYS},
                             sort_keys=True).encode())


def portal_rows():
    """The shared, once-per-process Portal query; None if unavailable."""
    try:
        return get_meetings()
    except (httpx.HTTPError, ValueError) as exc:
        print(f'[ran-plenary] Portal unavailable ({exc}); finding the meeting folder by name')
        return None



@dataclass
class Bundle:
    manifest: dict
    timeplan: bytes
    agenda: bytes

    def save(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'timeplan.bin').write_bytes(self.timeplan)
        (directory / 'agenda.csv').write_bytes(self.agenda)
        write_json(directory / 'manifest.json', self.manifest)

    @classmethod
    def load(cls, directory: Path):
        manifest = read_json(directory / 'manifest.json')
        data = [(directory / file).read_bytes() for file in ('timeplan.bin', 'agenda.csv')]
        for key, content in zip(('timeplan', 'agenda'), data):
            if digest(content) != manifest[key]['sha256']:
                raise ValueError(f'Corrupt {key} cache')
        return cls(manifest, *data)


class NothingNewer(ValueError):
    """The Chair listing has no timeplan at least as new as the built one."""


def meeting_id(number: int) -> str:
    return f'ran#{number}'


def rank(meeting: str) -> int:
    return int(meeting.split('#')[1])


def meeting_dates(cfg, rows, previous) -> dict[str, meeting_turn.Dates]:
    built = {**previous, 'meeting_id': meeting_id(previous['meeting_number'])} if previous.get('meeting_number') else {}
    return meeting_turn.known_dates(meeting_folders.wg_rows('ran-plenary', rows), built,
                                    {meeting_id(key): value for key, value in cfg['meetings'].items()})


def listed_timeplans(html: str, listing_url: str) -> list[dict]:
    candidates = []
    skipped = []
    for anchor in BeautifulSoup(html, 'html.parser').find_all('a', href=True):
        url = urljoin(listing_url, anchor['href'])
        name = unquote(urlparse(url).path.rsplit('/', 1)[-1])
        match = FILE.fullmatch(name)
        if not match:
            skipped.append(name)
            continue
        row = anchor.find_parent('tr')
        uploaded = row.get_text(' ', strip=True) if row else ''
        timestamp = re.search(r'\d{4}[/-]\d{2}[/-]\d{2}\s+\d{2}:\d{2}(?::\d{2})?', uploaded)
        candidates.append({'url': url, 'name': name, 'meeting_number': int(match.group(1)),
                           'version': int(match.group(2)), 'listing_metadata': uploaded,
                           'uploaded_at': timestamp.group().replace('/', '-') if timestamp else ''})
    notices.unreadable_schedules('ran-plenary', 'RAN Plenary', skipped, FILE.fullmatch, FORMATS)
    return candidates


def select_timeplan(html: str, listing_url: str, previous: dict, dates: dict | None = None, now=None,
                    more=()) -> dict:
    """The timeplan to build from the Chair listing and more (Invitation/ copies)."""
    candidates = [*listed_timeplans(html, listing_url), *more]
    if not candidates:
        raise NothingNewer('No RAN timeplan found in Chair listing')
    built = meeting_id(previous['meeting_number']) if previous.get('meeting_number') else None
    meeting = meeting_turn.current_meeting(built, {meeting_id(c['meeting_number']) for c in candidates}, dates or {},
                                           now or meeting_turn.right_now(), rank)
    candidates = [c for c in candidates if meeting_id(c['meeting_number']) == meeting]
    if not candidates:
        raise NothingNewer(f'No timeplan of {meeting} listed')
    # The same version in the Chair folder wins over an Invitation/ copy.
    chosen = max(candidates, key=lambda c: (c['meeting_number'], c['version'], c['url'].startswith(listing_url),
                                            c['uploaded_at'], c['name']))
    old_rank = (previous.get('meeting_number', 0), previous.get('version', 0))
    if (chosen['meeting_number'], chosen['version']) < old_rank:
        raise NothingNewer('Chair listing would roll back the last successful timeplan')
    return chosen


def built_bundle(cfg, previous, reason) -> Bundle:
    """The last built inputs, read back from the shared 3GPP cache.

    The sync area follows the meeting: the Chair folder and its timeplans
    appear and disappear. Their absence keeps the page; it is not an error.
    """
    plan_info, agenda_info = previous.get('timeplan') or {}, previous.get('agenda') or {}
    plan = remote_files.cached(plan_info['url'], plan_info.get('sha256')) if plan_info.get('url') else None
    agenda = remote_files.cached(agenda_info['url'], agenda_info.get('sha256')) if agenda_info.get('url') else b''
    if plan is None or agenda is None:
        raise ValueError(f'{reason}, and the last built inputs are not cached')
    print(f"[ran-plenary] {reason}; keeping {plan_info.get('name')}")
    return Bundle({'meeting_number': previous['meeting_number'], 'version': previous['version'],
                   'config_hash': config_hash(cfg), 'timeplan': plan_info, 'agenda': agenda_info}, plan, agenda)


def fetch_agenda(cfg, number, previous, http, cached, rows=None, dates=None, now=None):
    """agenda.csv from the meeting folder, else the sync folder, else as built, else none.

    The sync copy does not name its meeting and stays until the folder is
    copied afresh, so it counts from the meeting's first day only. Before that
    a page without AI names is better than one with the last meeting's.
    """
    meeting = meeting_id(number)
    folder = meeting_folders.resolve('ran-plenary', [meeting], rows=rows,
                                     override=cfg['meeting_specific_override'],
                                     recorded=cfg['meeting_specific'], root=cfg['archive_url'],
                                     http=http).get(meeting)
    urls = [folder + 'Agenda/agenda.csv'] if folder else []
    if meeting_turn.has_started(meeting, dates or {}, now or meeting_turn.right_now()):
        urls.append(cfg['agenda_url'])
    for url in urls:
        try:
            return fetch_file(http, url, previous.get('agenda', {}), cached.agenda if cached else None)
        except httpx.HTTPError as exc:
            if not remote_files.is_absent(exc):
                raise
    old = previous.get('agenda') or {}
    if previous.get('meeting_number') == number and old.get('url'):
        body = remote_files.cached(old['url'], old.get('sha256'))
        if body is not None:
            print(f'[ran-plenary] No agenda.csv listed for RAN#{number}; keeping the built one')
            return body, old
    print(f'[ran-plenary] No agenda.csv for RAN#{number} yet')
    return b'', {'url': '', 'sha256': digest(b'')}



def invitation_timeplans(cfg, previous, dates, rows, http, now) -> list[dict]:
    """Timeplans in the meeting folders' Invitation/.

    The chair puts the first versions there before the sync Chair folder
    has them (RAN#114 v00 on 2026-12-07).
    """
    built = meeting_id(previous['meeting_number']) if previous.get('meeting_number') else None
    folders = meeting_folders.resolve('ran-plenary', meeting_turn.to_read(built, dates, now), rows=rows,
                                      override=cfg['meeting_specific_override'],
                                      recorded=cfg['meeting_specific'], root=cfg['archive_url'], http=http)
    found = []
    for folder in folders.values():
        url = folder + 'Invitation/'
        try:
            found += listed_timeplans(remote_files.get_listing(url, http=http).text, url)
        except httpx.HTTPError as exc:
            if not remote_files.is_absent(exc):
                raise
    return found


def fetch_bundle(cfg, previous, http, cache_dir=DOWNLOADS / 'inputs', *, rows=None, now=None) -> Bundle:
    now = now or meeting_turn.right_now()
    dates = meeting_dates(cfg, rows, previous)
    try:
        html = remote_files.get_listing(cfg['chair_url'], http=http).text
    except httpx.HTTPError as exc:
        if not (remote_files.is_absent(exc) and previous.get('timeplan')):
            raise
        html = ''
    try:
        chosen = select_timeplan(html, cfg['chair_url'], previous, dates, now,
                                 invitation_timeplans(cfg, previous, dates, rows, http, now))
    except NothingNewer as exc:
        if not previous.get('timeplan'):
            raise
        return built_bundle(cfg, previous, str(exc))
    cached = None
    try:
        cached = Bundle.load(cache_dir)
    except (OSError, ValueError, KeyError):
        pass
    plan, plan_info = fetch_file(http, chosen['url'], previous.get('timeplan', {}),
                                cached.timeplan if cached else None)
    agenda, agenda_info = fetch_agenda(cfg, chosen['meeting_number'], previous, http, cached, rows, dates, now)
    manifest = {'meeting_number': chosen['meeting_number'], 'version': chosen['version'],
                'config_hash': config_hash(cfg), 'timeplan': {**chosen, **plan_info}, 'agenda': agenda_info}
    return Bundle(manifest, plan, agenda)


def local_bundle(path: Path, cfg, previous) -> Bundle:
    from .document import extract_document
    data = path.read_bytes()
    number = extract_document(data, path.name)['meeting_number']
    if cfg.get('local_agenda'):
        agenda_path = Path(cfg['local_agenda'])
        agenda = agenda_path.read_bytes()
        agenda_info = {'url': str(agenda_path), 'sha256': digest(agenda)}
    else:
        cached = Bundle.load(DOWNLOADS / 'inputs')
        if cached.manifest['meeting_number'] != number:
            raise ValueError('Local timeplan needs an agenda for the same meeting; configure local_agenda')
        agenda, agenda_info = cached.agenda, cached.manifest['agenda']
    match = FILE.fullmatch(path.name)
    return Bundle({'meeting_number': number, 'version': int(match.group(2)) if match else 0,
                   'config_hash': config_hash(cfg),
                   'timeplan': {'name': path.name, 'url': str(path.resolve()), 'sha256': digest(data)},
                   'agenda': agenda_info}, data, agenda)


def portal_meeting(number: int, rows=None) -> dict:
    """RAN#number from the shared Portal query (one per process, all WGs)."""
    rows = get_meetings() if rows is None else rows
    matches = {m['Id']: m for m in rows if m.get('TBId') == TB_IDS['ran-plenary'] and
               re.fullmatch(rf'(?:3GPP)?RAN\s*#\s*{number}', m.get('Title', ''), re.I)}
    if len(matches) != 1:
        raise ValueError(f'Expected exactly one Portal RAN#{number} meeting; configure metadata for historical meetings')
    m = next(iter(matches.values()))
    reference = timezone_reference(m) or {}
    return {'starts_at': reference.get('starts_at', m['StartDate']),
            'ends_at': reference.get('ends_at', m['EndDate']),
            'starts_on': m['StartDate'][:10], 'ends_on': m['EndDate'][:10],
            'location': m.get('Location', ''), 'country': m.get('Country', ''),
            'portal_timezone': m.get('StartTimeZone', ''), 'portal_id': m['Id']}
