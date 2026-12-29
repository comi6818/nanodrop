"""Receiving choices belong to one verified Apple account, across certificate renewals."""
import hashlib
import json
import os
from pathlib import Path
import tempfile

OPTIONS = ('auto_accept', 'keep_airdrop', 'other_accounts')


def _account(profile):
    return hashlib.sha256(profile.record.account.encode()).hexdigest()


def load(settings, profile):
    try:
        with settings.with_name('receiving.json').open('rb') as src:
            content = src.read(1025)
            if len(content) > 1024:
                return
            data = json.loads(content)
    except (OSError, ValueError):
        return  # Default to explicit consent and timed visibility.
    if isinstance(data, dict) and data.get('account') == _account(profile):
        for key in OPTIONS:
            setattr(profile, key, data.get(key) is True)


def configure(engine, action, enabled):
    with engine.lock:
        profile = engine.profile
        if not profile or not engine.settings or not engine.restricted:
            raise ValueError('Verify your Apple ID before changing receiving options.')
        if engine.job or type(enabled) is not bool:
            raise ValueError('Finish the current transfer before changing receiving options.')
        profile.check()
        data = {key: getattr(profile, key) for key in OPTIONS}
        data['account'] = _account(profile)
        data[action] = enabled
        path = engine.settings.with_name('receiving.json')
        out = tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False)
        try:
            with out:
                json.dump(data, out)
            os.replace(out.name, path)
        finally:
            Path(out.name).unlink(missing_ok=True)
        setattr(profile, action, enabled)
        if action == 'keep_airdrop' and not enabled:
            engine.radio.stop()
