"""Normalize an Antigravity desktop quota snapshot."""
from datetime import datetime
import json
import math
import os
from pathlib import Path
import time


WINDOW_NAMES = {'5h': '5小时', 'weekly': '一周', 'other': '当前窗口'}
CAPSULE_WINDOWS = {'5h': '5h', 'week': 'weekly', 'weekly': 'weekly', 'other': 'other'}


def snapshot_path(profile):
    return Path(profile) / '.gemini' / 'config' / 'agy-gemini-pet' / 'quota_snapshot.json'


def capsule_export_path(profile):
    return Path(profile) / '.gemini' / 'config' / 'agy-capsule' / 'quota-export.json'


def export_paths(profile):
    return snapshot_path(profile), capsule_export_path(profile)


def _valid_stamp(value, limit):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value <= limit


def _capsule_group_name(name):
    label = name.strip()
    if label.startswith('Antigravity (') and label.endswith(')'):
        inner = label[len('Antigravity ('):-1].strip()
        if inner:
            label = inner
    return label[:100]


def _capsule_reset(value):
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return float(value)
    return reset_time(value)


def _normalize_capsule_export(document, now, fallback_observed=None):
    providers = document.get('providers')
    if not isinstance(providers, list):
        raise ValueError('Invalid Antigravity quota providers')
    pools = {}
    observed = None
    for provider in providers[:64]:
        if not isinstance(provider, dict):
            continue
        name = provider.get('name')
        stamp = provider.get('updated_at')
        raw_windows = provider.get('windows')
        if not isinstance(name, str) or not _valid_stamp(stamp, now + 60) or not isinstance(raw_windows, list):
            continue
        label = _capsule_group_name(name)
        if not label or label in pools:
            continue
        observed = float(stamp) if observed is None else max(observed, float(stamp))
        windows = {}
        for item in raw_windows[:24]:
            if not isinstance(item, dict):
                continue
            raw_key = item.get('label')
            key = CAPSULE_WINDOWS.get(raw_key.strip().lower()) if isinstance(raw_key, str) else None
            if not key or key not in WINDOW_NAMES or key in windows:
                continue
            used = item.get('used_percentage')
            valid = type(used) in (float, int) and math.isfinite(used) and 0 <= used <= 100
            reset = _capsule_reset(item.get('resets_at'))
            windows[key] = {
                'name': WINDOW_NAMES[key],
                'remaining': round(100 - used, 1) if valid else None,
                'resetsAt': reset,
                'group': label,
            }
        if windows:
            pools[label] = [windows[key] for key in WINDOW_NAMES if key in windows]
    if observed is None:
        if not providers and _valid_stamp(fallback_observed, now + 60):
            return {'pools': {}, 'observed': float(fallback_observed)}
        raise ValueError('Invalid Antigravity quota timestamp')
    return {'pools': pools, 'observed': observed}


def reset_time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def normalize_quota(document, now=None, fallback_observed=None):
    now = time.time() if now is None else now
    if isinstance(document, dict) and 'providers' in document and 'version' not in document and 'groups' not in document:
        return _normalize_capsule_export(document, now, fallback_observed=fallback_observed)
    if not isinstance(document, dict) or document.get('version') != 1:
        raise ValueError('Unsupported Antigravity quota snapshot')
    stamp = document.get('updatedAtMs')
    if not _valid_stamp(stamp, (now + 60) * 1000):
        raise ValueError('Invalid Antigravity quota timestamp')
    pools = {}
    if not isinstance(document.get('groups'), list):
        raise ValueError('Invalid Antigravity quota groups')
    for group in document['groups'][:64]:
        if not isinstance(group, dict) or not isinstance(group.get('displayName'), str) or not isinstance(group.get('buckets'), list):
            continue
        label = group['displayName'].strip()[:100]
        if not label or label in pools:
            continue
        windows = {}
        for bucket in group['buckets'][:24]:
            if not isinstance(bucket, dict):
                continue
            key = bucket.get('window')
            if not isinstance(key, str) or key not in WINDOW_NAMES or key in windows:
                continue
            fraction = bucket.get('remainingFraction')
            valid = type(fraction) in (float, int) and 0 <= fraction <= 1 and math.isfinite(fraction)
            reset = reset_time(bucket.get('resetTime'))
            windows[key] = {'name': WINDOW_NAMES[key], 'remaining': round(fraction * 100, 1) if valid else None,
                            'resetsAt': reset, 'group': label}
        if windows:
            pools[label] = [windows[key] for key in WINDOW_NAMES if key in windows]
    return {'pools': pools, 'observed': stamp / 1000}


def read_quota(path, now=None):
    try:
        with Path(path).open('rb') as stream:
            contents = stream.read(131073)
            mtime = os.fstat(stream.fileno()).st_mtime
        if len(contents) <= 131072:
            return normalize_quota(json.loads(contents), now=now, fallback_observed=mtime)
    except (OSError, ValueError, RecursionError):
        pass
    return None


def read_exported_quota(profile, now=None):
    candidates = [read_quota(path, now=now) for path in export_paths(profile)]
    valid = [item for item in candidates if item is not None]
    if not valid:
        return None
    populated = [item for item in valid if item['pools']]
    return max(populated or valid, key=lambda item: item['observed'])


def quota_view(snapshot, selected, now=None):
    if snapshot is None:
        return [], '未发现 Antigravity 额度桥接数据'
    now = time.time() if now is None else now
    pools = snapshot['pools']
    if not pools:
        return [], 'Antigravity 账户未提供额度窗口'
    pool = selected if selected in pools else next(iter(pools))
    observed = snapshot['observed']
    when = time.strftime('%H:%M', time.localtime(observed))
    if now - observed > 120:
        return [dict(w, remaining=None, pending=True) for w in pools[pool]], f'{pool} {when} 待刷新'
    return pools[pool], f'{pool} {when}'
