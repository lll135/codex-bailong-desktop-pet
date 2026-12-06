"""Cancellable background refresh for the selected Antigravity card."""
import sqlite3
import time
from datetime import datetime

from PySide6.QtCore import QThread

from antigravity_usage import AntigravityUsage
from antigravity_ls import (fetch_user_plan, get_cascade_model_config_data,
                            get_cascade_trajectory_generator_metadata, retrieve_user_quota_summary)
from antigravity_quota import normalize_quota, read_exported_quota, read_quota, snapshot_path
from antigravity_sidecar import request


def query_quota(profile, minimum_observed=0):
    fallback = None
    for fetch in (request,retrieve_user_quota_summary,get_cascade_model_config_data):
        try:quota=normalize_quota(fetch(profile))
        except (OSError,ValueError,RecursionError):continue
        if not quota['pools']:
            continue
        has_windows = any(window['name'] in ('5小时', '一周')
                          for windows in quota['pools'].values() for window in windows)
        if quota['observed'] >= minimum_observed and (not minimum_observed or has_windows):
            return quota
        rank = (has_windows, quota['observed'])
        if fallback is None or rank > fallback[0]:
            fallback = rank, quota
    return fallback[1] if fallback else None


class AntigravityData(QThread):
    def __init__(self, index, conversations, profile, parent=None):
        super().__init__(parent)
        self.index = AntigravityUsage(index, conversations)
        self.snapshot = None
        self.profile = profile
        self.quota = None
        self.quota_group = ''
        self.project_range = None
        self.priority_sessions = ()
        self.quota_after = 0
        self._metadata_cache = {}

    def _metadata(self, sid, request):
        revision = (request.get('idx'), request.get('stamp'))
        now = time.monotonic()
        cached = self._metadata_cache.pop(sid, None)
        if not cached or cached[0] != revision or now - cached[1] >= 3:
            cached = (revision, now, get_cascade_trajectory_generator_metadata(self.profile, sid))
        self._metadata_cache[sid] = cached
        if len(self._metadata_cache) > 16:
            self._metadata_cache.pop(next(iter(self._metadata_cache)))
        return cached[2]

    def _enrich(self, snapshot, targets, titles):
        rates = snapshot.setdefault('historical_rate', {'historical': True, 'details': []})
        details = rates['details']
        by_session = {row['session']: row for row in details}
        requests = snapshot.get('session_requests') or {}
        report_rates = snapshot.get('rates') or snapshot.get('report_rates')
        today = snapshot.get('today') or datetime.now().date().isoformat()
        ttft_hours = {}
        for sid in targets[:2]:
            if self.isInterruptionRequested():
                break
            request = (requests.get(sid) or [{}])[0]
            metadata = self._metadata(sid, request)
            if not metadata:
                continue
            used, limit = metadata['context_used'], metadata['context_limit']
            if used is not None and limit:
                snapshot.setdefault('session_context', {})[sid] = dict(
                    used=used, limit=limit, percent=round(100 * used / limit, 1))
            if metadata['token_breakdown'] is not None:
                snapshot.setdefault('session_context_breakdown', {})[sid] = metadata['token_breakdown']
            row = by_session.get(sid)
            speed, ttft = metadata['tok_per_sec'], metadata['ttft_ms']
            if row is None and (speed > 0 or ttft > 0):
                row = dict(session=sid, name=titles.get(sid) or ('会话 ' + sid[-8:]),
                           stamp=request.get('stamp'), rate=None, historical=True)
                details.append(row)
            if row is not None and speed > 0:
                row.update(rate=speed, metric='response_output')
            if row is not None and ttft > 0:
                row['ttft_ms'] = ttft
            stamp = request.get('stamp') or (row or {}).get('stamp')
            if report_rates and ttft > 0 and stamp:
                local = datetime.fromtimestamp(stamp)
                if local.date().isoformat() == today:
                    previous = ttft_hours.get(local.hour)
                    if previous is None or stamp > previous[0]:
                        ttft_hours[local.hour] = stamp, ttft
        leading = next((row for row in details if row.get('metric') == 'response_output'), None)
        if leading:
            rates.update(rate=leading['rate'], metric='response_output')
        leading = leading or (details[0] if details else {})
        if leading.get('ttft_ms'):
            rates['ttft_ms'] = leading['ttft_ms']
        rates['sessions'] = len(details)
        if ttft_hours:
            hourly = report_rates.get('today') or []
            for hour, (_, ttft) in ttft_hours.items():
                if hour < len(hourly):
                    hourly[hour] = dict(hourly[hour] or {}, first_token_ms=ttft)
            day = (report_rates.get('days') or {}).get(today)
            if day is not None:
                day['first_token_ms'] = max(ttft_hours.values())[1]

    def run(self):
        sessions = tuple(self.priority_sessions)
        quota_group = str(self.quota_group or '')
        project_range = self.project_range
        self.quota = query_quota(self.profile, self.quota_after)
        if not self.quota or self.quota['observed'] < self.quota_after:
            exported = read_exported_quota(self.profile)
            if exported and (not self.quota or (exported['pools'] and exported['observed'] > self.quota['observed'])):
                self.quota = exported
        try:
            self.snapshot = self.index.refresh(
                self.isInterruptionRequested,
                priority_sessions=sessions,
                quota=self.quota,
                quota_group=quota_group,
                profile=self.profile,
                calendar_range=project_range,
            )
        except (OSError, sqlite3.Error, ValueError):
            self.snapshot = {'provider': 'antigravity', 'unavailable': True, 'partial': True}
        if self.isInterruptionRequested():
            return
        if isinstance(self.snapshot, dict) and not self.snapshot.get('unavailable'):
            from antigravity import conversation_overview
            rate_sessions = [row['session'] for row in (self.snapshot.get('historical_rate') or {}).get('details', ())]
            targets = list(dict.fromkeys((*self.snapshot.get('recent_sessions', ()), *rate_sessions, *sessions)))
            overview = conversation_overview(self.profile, targets)
            titles = {sid: info['title'] for sid, info in overview.items() if info.get('title')}
            if titles:
                self.snapshot['session_titles'] = titles
                for row in (self.snapshot.get('historical_rate') or {}).get('details', ()):
                    if row.get('session') in titles:
                        row['name'] = titles[row['session']]
            metadata_targets = list(dict.fromkeys((*rate_sessions[:1], *sessions, *targets)))
            self._enrich(self.snapshot, metadata_targets, titles)
        if not self.isInterruptionRequested() and self.snapshot is not None:
            plan = fetch_user_plan(self.profile)
            if plan is not None:
                self.snapshot['user_status'] = plan
