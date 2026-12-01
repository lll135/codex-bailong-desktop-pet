"""Read quota and waiting status from the local Antigravity language server."""
from functools import lru_cache
import http.client
import json
import re
import socket
import ssl
from statistics import median
from threading import Timer
import time
from pathlib import Path
from urllib.parse import unquote

import psutil

from antigravity_quota import reset_time


UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.I | re.ASCII)
METADATA = {'metadata': {'ideName': 'antigravity', 'extensionName': 'antigravity', 'locale': 'en'}}
RPC_LIMIT = 2 * 1024 * 1024
FILE_LIMIT = 128 * 1024
_hubs = {}


def _object(value):
    return value if isinstance(value, dict) else {}


def _array(value):
    return value if isinstance(value, list) else []


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _read_object(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(FILE_LIMIT + 1)
        if len(data) <= FILE_LIMIT:
            return _object(json.loads(data))
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _port(value):
    return value if type(value) is int and 1 <= value <= 65535 else None


def _alive(pid):
    try:
        return type(pid) is int and pid > 0 and psutil.pid_exists(pid)
    except (OSError, OverflowError, psutil.Error):
        return False


def discover_live_hub(profile):
    profile = Path(profile)
    now = time.monotonic()
    cached = _hubs.get(profile)
    if cached and now - cached[0] < 10 and _alive(cached[1]['pid']):
        return cached[1]

    candidates = []
    try:
        for path in (profile / '.gemini' / 'antigravity' / 'daemon').glob('hub_*.json'):
            try:
                candidates.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    except OSError:
        return None
    for _, path in sorted(candidates, reverse=True):
        raw = _read_object(path)
        token = raw.get('csrfToken')
        http_port, https_port = _port(raw.get('httpPort')), _port(raw.get('httpsPort'))
        pid = raw.get('pid')
        if _text(token) and (http_port or https_port) and _alive(pid):
            hub = dict(pid=pid, csrfToken=token, httpPort=http_port, httpsPort=https_port)
            _hubs[profile] = now, hub
            return hub
    return None


def _abort(connection_socket):
    try:
        connection_socket.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _call(profile, method, body):
    hub = discover_live_hub(profile)
    if hub is None:
        return None
    path = '/exa.language_server_pb.LanguageServerService/' + method
    headers = {'Content-Type': 'application/json', 'x-codeium-csrf-token': hub['csrfToken']}
    payload = json.dumps(body).encode('utf-8')
    deadline = time.monotonic() + 2.2
    for scheme in ('http', 'https'):
        port = hub[scheme + 'Port']
        remaining = deadline - time.monotonic()
        if port is None or remaining <= 0:
            continue
        timeout = min(remaining, 1.1) if scheme == 'http' and hub['httpsPort'] else remaining
        attempt_end = time.monotonic() + timeout
        if scheme == 'http':
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
        else:
            connection = http.client.HTTPSConnection('127.0.0.1', port, timeout=remaining,
                                                     context=ssl._create_unverified_context())
        timer = None
        try:
            connection.connect()
            timer = Timer(max(0, attempt_end - time.monotonic()), _abort, (connection.sock,))
            timer.daemon = True
            timer.start()
            connection.request('POST', path, body=payload, headers=headers)
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    continue
                data = bytearray()
                while len(data) <= RPC_LIMIT and time.monotonic() < attempt_end:
                    chunk = response.read1(min(65536, RPC_LIMIT + 1 - len(data)))
                    if not chunk:
                        if not response.length and time.monotonic() < attempt_end:
                            result = json.loads(data)
                            if isinstance(result, dict) and not result.get('error'):
                                return result
                        break
                    data.extend(chunk)
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            pass
        finally:
            if timer is not None:
                timer.cancel()
            connection.close()
    return None


def _quota(groups):
    return dict(version=1, updatedAtMs=int(time.time() * 1000), groups=groups) if groups else None


def retrieve_user_quota_summary(profile):
    result = _object(_call(profile, 'RetrieveUserQuotaSummary', METADATA))
    root = result.get('response')
    if not isinstance(root, dict):
        root = result
    groups = []
    for group in _array(root.get('groups')):
        group = _object(group)
        label = _text(group.get('displayName'))
        windows = {}
        for raw in _array(group.get('buckets')):
            bucket = _object(raw)
            window = bucket.get('window')
            if window in ('5h', 'weekly') and window not in windows:
                windows[window] = dict(window=window, resetTime=bucket.get('resetTime'),
                                       remainingFraction=bucket.get('remainingFraction'))
        if label and windows:
            groups.append(dict(displayName=label, buckets=list(windows.values())))
    return _quota(groups)


def _model_family(config, label):
    text = ' '.join((label, _text(config.get('modelId')), _text(config.get('provider')))).lower()
    if 'argon' not in text and re.search(r'gemini|google', text):
        return 'Google Gemini'
    if re.search(r'claude|anthropic|opus|sonnet|haiku', text):
        return 'Anthropic Claude'
    if 'argon' in text:
        return 'Gemini 4 Argon'
    if re.search(r'openai|\bgpt|codex', text):
        return 'OpenAI'
    return '通用额度'


def get_cascade_model_config_data(profile):
    result = _object(_call(profile, 'GetCascadeModelConfigData', {}))
    seen = set()
    groups = {}
    for raw in _array(result.get('clientModelConfigs')):
        config = _object(raw)
        identity = _object(config.get('modelOrAlias'))
        model = _text(identity.get('model')) or _text(identity.get('alias'))
        label = _text(config.get('label'))
        if config.get('disabled') or not label or not model or model == 'MODEL_UNSPECIFIED' or model in seen:
            continue
        seen.add(model)
        info = _object(config.get('quotaInfo'))
        reset = _text(info.get('resetTime'))
        fraction = info.get('remainingFraction', 0 if reset else None)
        try:
            fraction = float(fraction) if type(fraction) in (int, float, str) else None
        except (ValueError, OverflowError):
            continue
        if fraction is None or not 0 <= fraction <= 1:
            continue
        family = _model_family(config, label)
        if family not in groups or fraction < groups[family]['remainingFraction']:
            groups[family] = dict(window='other', remainingFraction=fraction, resetTime=reset)
    return _quota([dict(displayName=label, buckets=[bucket]) for label, bucket in groups.items()])


def get_all_cascade_trajectories(profile):
    return _call(profile, 'GetAllCascadeTrajectories', {'excludeSubtrajectories': True})


def get_user_status(profile):
    return _call(profile, 'GetUserStatus', METADATA)


@lru_cache(maxsize=8)
def _plan_cache(profile):
    return {}


def fetch_user_plan(profile):
    cache = _plan_cache(Path(profile))
    now = time.monotonic()
    if now < cache.get('expires', 0):
        return cache['value']
    status = _object(get_user_status(profile)).get('userStatus')
    value = None
    if isinstance(status, dict):
        plan = _object(_object(status.get('planStatus')).get('planInfo'))
        value = dict(plan_name=_text(plan.get('planName')), email=_text(status.get('email')),
                     user_name=_text(status.get('name')))
    cache.update(value=value, expires=now + (120 if value is not None else 3))
    return value


def _token_count(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,16}', value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 2**53 else None


def _duration_ms(value):
    if isinstance(value, str):
        match = re.fullmatch(r'([0-9]{1,12}(?:\.[0-9]{1,9})?)s', value.strip(), re.I)
        value = float(match[1]) * 1000 if match else 0
    return value if type(value) in (int, float) and 0 < value <= 2**53 else 0


def _token_breakdown(window, used):
    breakdown = _object(window.get('tokenBreakdown'))
    if not isinstance(breakdown.get('groups'), list):
        return None
    groups = []
    for group in breakdown['groups']:
        if not isinstance(group, dict):
            continue
        children = [
            dict(name=_text(child.get('name')), tokens=_token_count(child.get('numTokens')) or 0)
            for child in _array(group.get('children'))[:12] if isinstance(child, dict)
        ]
        groups.append(dict(name=_text(group.get('name')), type=_text(group.get('type')),
                           tokens=_token_count(group.get('numTokens')) or 0, children=children))
    total = _token_count(breakdown.get('totalTokens')) or used or sum(group['tokens'] for group in groups)
    return dict(total_tokens=total, groups=groups)


def get_cascade_trajectory_generator_metadata(profile, cascade_id):
    cascade_id = _text(cascade_id).lower().removeprefix('antigravity:')
    if not UUID.fullmatch(cascade_id):
        return None
    response = _object(_call(profile, 'GetCascadeTrajectoryGeneratorMetadata', {
        'cascadeId': cascade_id, 'generatorMetadataOffset': 0, 'includeMessages': False,
    }))
    entries = _array(response.get('generatorMetadata'))
    if not entries:
        return None
    primary, fallback = [], []
    used, limit, breakdown, label, ttft = None, None, None, '', 0
    for item in reversed(entries):
        item = _object(item)
        chat = _object(item.get('chatModel'))
        if not chat:
            continue
        planner = _object(item.get('plannerConfig'))
        requested = _object(planner.get('requestedModel'))
        label = label or next(filter(None, map(_text, (
            chat.get('modelDisplayName'), planner.get('modelName'), chat.get('responseModel'),
            requested.get('model'), requested.get('alias'), chat.get('model'),
        ))), '')
        window = _object(_object(chat.get('chatStartMetadata')).get('contextWindowMetadata'))
        if used is None:
            used = _token_count(window.get('estimatedTokensUsed'))
        limit = limit or _token_count(window.get('maxContextTokens'))
        if breakdown is None:
            breakdown = _token_breakdown(window, _token_count(window.get('estimatedTokensUsed')))
        ttft = ttft or round(_duration_ms(chat.get('timeToFirstToken')))
        duration = _duration_ms(chat.get('streamingDuration'))
        usage = _object(chat.get('usage'))
        tokens = _token_count(usage.get('responseOutputTokens'))
        if not tokens and _token_count(usage.get('thinkingOutputTokens', 0)) == 0:
            tokens = _token_count(usage.get('outputTokens'))
        if tokens and duration >= 450:
            rate = tokens * 1000 / duration
            if 0 < rate <= 600:
                if duration >= 800 and len(primary) < 5:
                    primary.append(rate)
                elif duration < 800 and len(fallback) < 3:
                    fallback.append(rate)
    samples = primary or fallback
    return dict(tok_per_sec=round(median(samples), 1) if samples else 0, ttft_ms=ttft,
                context_used=used, context_limit=limit, token_breakdown=breakdown, model_label=label)


def _folder_label(uri):
    return unquote(_text(uri)).replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]


@lru_cache(maxsize=8)
def _project_names(directory, mtime_ns):
    names = {}
    for path in directory.glob('*.json'):
        if not UUID.fullmatch(path.stem):
            continue
        project = _read_object(path)
        name = _text(project.get('name'))
        for raw in _array(_object(project.get('projectResources')).get('resources')):
            if name:
                break
            resource = _object(raw)
            name = _folder_label(resource.get('folderUri') or _object(resource.get('gitFolder')).get('folderUri'))
        if name:
            names[path.stem.lower()] = name
    return names


def _project_name(profile, summary):
    metadata = _object(summary.get('trajectoryMetadata'))
    project_id = _text(metadata.get('projectId')).lower()
    if UUID.fullmatch(project_id):
        directory = Path(profile) / '.gemini' / 'config' / 'projects'
        try:
            name = _project_names(directory, directory.stat().st_mtime_ns).get(project_id)
            if name:
                return name
        except OSError:
            pass
    workspaces = _array(summary.get('workspaces')) + _array(metadata.get('workspaces'))
    uris = [_object(w).get('workspaceFolderAbsoluteUri') for w in workspaces] + _array(metadata.get('workspaceUris'))
    for uri in uris:
        label = _folder_label(uri)
        if label:
            return label
    return _text(_object(summary.get('annotations')).get('title')) or _text(summary.get('summary')) or '当前项目'


def classify_waiting_step(waiting):
    step = _object(waiting.get('step', waiting))
    for case, reason, display in (
        ('askQuestion', 'input', '提问等待回答'),
        ('runCommand', 'approval', '终端命令待确认'),
        ('openBrowserUrl', 'approval', '打开网页待确认'),
    ):
        if step.get('case') == case or case in step:
            return reason, display
    return 'approval', '等待确认'


def fetch_live_waiting_projects(profile):
    summaries = _object(get_all_cascade_trajectories(profile)).get('trajectorySummaries')
    if not isinstance(summaries, dict):
        return None
    waiting = {}
    now = time.time()
    for conv_id, raw in summaries.items():
        conv_id = conv_id.strip().lower()
        if not UUID.fullmatch(conv_id):
            continue
        summary = _object(raw)
        if summary.get('killed') or summary.get('latestExecutorTerminationReason') == 'EXECUTOR_TERMINATION_REASON_USER_CANCELED':
            continue
        active = summary.get('status') in ('CASCADE_RUN_STATUS_RUNNING', 'CASCADE_RUN_STATUS_BUSY')
        steps = _array(summary.get('waitingSteps'))
        if not steps or not (active or summary.get('hasActiveChildren')):
            continue
        first = _object(steps[0])
        reason, display = classify_waiting_step(first)
        index = first.get('stepIndex')
        if isinstance(index, str) and re.fullmatch(r'[0-9]{1,10}', index):
            index = int(index)
        sid = 'antigravity:' + conv_id
        updated = reset_time(summary.get('lastModifiedTime'))
        waiting[sid] = dict(session=sid, state='waiting', waiting_reason=reason, display=display,
                            title=_project_name(profile, summary)[:100],
                            step_index=index if type(index) is int and index >= 0 else 0,
                            updated_at_ms=int((now if updated is None else updated) * 1000))
    return waiting
