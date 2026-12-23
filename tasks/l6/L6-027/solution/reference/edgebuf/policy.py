from copy import deepcopy

DEFAULT_POLICY = {
    'routine_window_sec': 5.0,
    'degraded_window_sec': 15.0,
    'restricted_window_sec': 30.0,
    'routine_send_interval_sec': 5.0,
    'degraded_send_interval_sec': 15.0,
    'restricted_send_interval_sec': 30.0,
    'max_batch_events': 64,
    'alarm_batch_events': 32,
    'compression': True,
    'fail_threshold': 4,
    'recover_successes': 2,
    'cooldown_sec': 10.0,
    'offline_probe_base_sec': 1.0,
    'max_probe_interval_sec': 15.0,
    'battery_low': 0.2,
    'battery_recover': 0.3,
    'disk_high_ratio': 0.85,
    'disk_recover_ratio': 0.75,
    'backlog_high_count': 500,
    'backlog_recover_count': 100,
    'alarm_max_delay_sec': 30.0,
    'max_batches_per_tick': 4,
    'decision_log_interval_sec': 30.0,
    'metrics_interval_sec': 10.0,
    'drop_policy': 'drop_newest_routine'
}

NUMERIC_KEYS = [k for k, v in DEFAULT_POLICY.items() if isinstance(v, (int, float)) and not isinstance(v, bool)]


def validate_policy(p):
    if not isinstance(p, dict):
        raise ValueError('policy must be object')
    extra = set(p.keys()) - set(DEFAULT_POLICY.keys())
    if extra:
        raise ValueError('unknown fields: ' + ','.join(sorted(extra)))
    for k in NUMERIC_KEYS:
        if k not in p or isinstance(p[k], bool) or not isinstance(p[k], (int, float)):
            raise ValueError('numeric field: ' + k)
    if p['routine_window_sec'] <= 0 or p['degraded_window_sec'] <= 0 or p['restricted_window_sec'] <= 0:
        raise ValueError('window must be positive')
    if p['routine_window_sec'] > 300 or p['degraded_window_sec'] > 300 or p['restricted_window_sec'] > 300:
        raise ValueError('window too large')
    if p['routine_send_interval_sec'] <= 0 or p['degraded_send_interval_sec'] <= 0 or p['restricted_send_interval_sec'] <= 0:
        raise ValueError('send interval must be positive')
    if int(p['max_batch_events']) != p['max_batch_events'] or p['max_batch_events'] < 1 or p['max_batch_events'] > 1024:
        raise ValueError('max_batch_events invalid')
    if int(p['alarm_batch_events']) != p['alarm_batch_events'] or p['alarm_batch_events'] < 1 or p['alarm_batch_events'] > 1024:
        raise ValueError('alarm_batch_events invalid')
    if int(p['fail_threshold']) != p['fail_threshold'] or p['fail_threshold'] < 1:
        raise ValueError('fail_threshold invalid')
    if int(p['recover_successes']) != p['recover_successes'] or p['recover_successes'] < 1:
        raise ValueError('recover_successes invalid')
    if p['cooldown_sec'] < 0 or p['offline_probe_base_sec'] <= 0 or p['max_probe_interval_sec'] < p['offline_probe_base_sec']:
        raise ValueError('probe/cooldown invalid')
    if not (0 <= p['battery_low'] <= 1 and 0 <= p['battery_recover'] <= 1):
        raise ValueError('battery threshold invalid')
    if p['battery_recover'] < p['battery_low']:
        raise ValueError('battery recover below low')
    if not (0 < p['disk_high_ratio'] <= 1 and 0 < p['disk_recover_ratio'] <= p['disk_high_ratio']):
        raise ValueError('disk threshold invalid')
    if p['backlog_high_count'] < 0 or p['backlog_recover_count'] < 0:
        raise ValueError('backlog invalid')
    if p['alarm_max_delay_sec'] <= 0 or p['max_batches_per_tick'] < 1:
        raise ValueError('alarm/max batches invalid')
    if int(p['max_batches_per_tick']) != p['max_batches_per_tick']:
        raise ValueError('max_batches_per_tick invalid')
    if p['decision_log_interval_sec'] <= 0 or p['metrics_interval_sec'] <= 0:
        raise ValueError('log interval invalid')
    if not isinstance(p['compression'], bool):
        raise ValueError('compression must be boolean')
    if p['drop_policy'] not in ('drop_newest_routine',):
        raise ValueError('unsupported drop policy')
    return p


def merge_policy(base, patch):
    out = deepcopy(base)
    if not isinstance(patch, dict):
        raise ValueError('policy patch must be object')
    for k, v in patch.items():
        out[k] = v
    return validate_policy(out)


class PolicyController:
    def __init__(self, config=None, state=None):
        self.config = deepcopy(DEFAULT_POLICY)
        if config:
            self.config.update(config)
        validate_policy(self.config)
        state = state or {}
        self.mode = state.get('mode', 'NORMAL')
        self.consecutive_fail = int(state.get('consecutive_fail', 0))
        self.success_streak = int(state.get('success_streak', 0))
        self.failures_total = int(state.get('failures_total', 0))
        self.successes_total = int(state.get('successes_total', 0))
        self.last_success_time = state.get('last_success_time', -1e9)
        self.last_transition_time = state.get('last_transition_time', -1e9)

    def to_state(self):
        return {
            'mode': self.mode,
            'consecutive_fail': self.consecutive_fail,
            'success_streak': self.success_streak,
            'failures_total': self.failures_total,
            'successes_total': self.successes_total,
            'last_success_time': self.last_success_time,
            'last_transition_time': self.last_transition_time
        }

    def update_config(self, config):
        validate_policy(config)
        self.config = deepcopy(config)

    def record_result(self, ok, t):
        if ok:
            self.successes_total += 1
            self.success_streak += 1
            self.consecutive_fail = 0
            self.last_success_time = t
        else:
            self.failures_total += 1
            self.consecutive_fail += 1
            self.success_streak = 0

    def backoff(self, mode=None):
        n = max(1, self.consecutive_fail)
        base = float(self.config['offline_probe_base_sec'])
        cap = float(self.config['max_probe_interval_sec'])
        if mode == 'DEGRADED':
            cap = min(cap, 8.0)
        return min(cap, base * (2 ** min(n - 1, 5)))

    def window_sec(self, mode=None):
        m = mode or self.mode
        if m == 'RESTRICTED':
            return float(self.config['restricted_window_sec'])
        if m == 'DEGRADED':
            return float(self.config['degraded_window_sec'])
        return float(self.config['routine_window_sec'])

    def send_interval(self, mode=None):
        m = mode or self.mode
        if m == 'RESTRICTED':
            return float(self.config['restricted_send_interval_sec'])
        if m == 'DEGRADED':
            return float(self.config['degraded_send_interval_sec'])
        return float(self.config['routine_send_interval_sec'])

    def routine_compression(self, mode=None):
        m = mode or self.mode
        return bool(self.config['compression'] and m in ('NORMAL', 'RESTRICTED'))

    def evaluate(self, t, battery, disk_ratio, backlog):
        cfg = self.config
        cur = self.mode
        desired = cur
        reason = 'stable'
        if self.consecutive_fail >= int(cfg['fail_threshold']):
            desired = 'OFFLINE'
            reason = 'consecutive_failures'
        elif cur == 'OFFLINE' and self.success_streak < int(cfg['recover_successes']):
            desired = 'OFFLINE'
            reason = 'waiting_for_recovery_successes'
        else:
            high_backlog = backlog > float(cfg['backlog_high_count'])
            high_disk = disk_ratio >= float(cfg['disk_high_ratio'])
            if battery <= float(cfg['battery_low']):
                desired = 'RESTRICTED'
                reason = 'low_battery'
            elif cur == 'RESTRICTED' and battery < float(cfg['battery_recover']):
                desired = 'RESTRICTED'
                reason = 'battery_hysteresis'
            elif cur == 'DEGRADED' and (disk_ratio > float(cfg['disk_recover_ratio']) or backlog > float(cfg['backlog_recover_count'])) and not (high_backlog or high_disk):
                desired = 'DEGRADED'
                reason = 'backlog_or_disk_hysteresis'
            elif high_disk or high_backlog:
                desired = 'DEGRADED'
                reason = 'disk_or_backlog_pressure'
            else:
                desired = 'NORMAL'
                reason = 'stable'
        if desired != cur:
            if desired == 'OFFLINE':
                if self.consecutive_fail < int(cfg['fail_threshold']):
                    return None
            if cur == 'OFFLINE' and self.success_streak < int(cfg['recover_successes']):
                return None
            if t - self.last_transition_time < float(cfg['cooldown_sec']):
                return None
            old = cur
            self.mode = desired
            self.last_transition_time = t
            return {
                'old_mode': old,
                'new_mode': desired,
                'time': t,
                'reason': reason,
                'evidence': {
                    'battery': battery,
                    'disk_ratio': disk_ratio,
                    'backlog': backlog,
                    'consecutive_fail': self.consecutive_fail,
                    'success_streak': self.success_streak,
                    'failures_total': self.failures_total,
                    'successes_total': self.successes_total,
                    'last_success_time': self.last_success_time
                }
            }
        return None
