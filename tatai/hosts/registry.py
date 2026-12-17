"""Registry aggregating the four host adapters and exposing unified snapshots for `/api/hosts`.

Downstream modules (`M2-2` permission config, `M4-1` settings, `M4-2` health panel)
look up adapters by host id or by any of the seven `ENDPOINTS` here. Individual
host subpackages (`tatai.hosts.<host>.*`) never import this module.
"""
import os

from tatai.core.approvals.model import ENDPOINTS
from tatai.hosts.antigravity.adapter import AntigravityAdapter
from tatai.hosts.claude.adapter import ClaudeAdapter
from tatai.hosts.codex.adapter import CodexAdapter
from tatai.hosts.origins import ENDPOINT_PROVIDER, PROVIDERS
from tatai.hosts.trae.adapter import TraeAdapter

ADAPTER_CLASSES = {
    'codex': CodexAdapter,
    'claude': ClaudeAdapter,
    'antigravity': AntigravityAdapter,
    'trae': TraeAdapter,
}


class HostRegistry:
    """Container holding one adapter instance per host."""

    def __init__(
        self,
        *,
        adapters=None,
        runner=None,
        home=None,
        path=None,
        applications_dirs=None,
        system_bin_dirs=None,
        cache_ttl=60.0,
    ):
        if adapters is not None:
            self._adapters = dict(adapters)
        else:
            kwargs = {
                'runner': runner,
                'home': home,
                'path': path,
                'applications_dirs': applications_dirs,
                'system_bin_dirs': system_bin_dirs,
                'cache_ttl': cache_ttl,
            }
            self._adapters = {host_id: ADAPTER_CLASSES[host_id](**kwargs) for host_id in PROVIDERS}

    def adapters(self):
        return dict(self._adapters)

    def get(self, host_id):
        adapter = self._adapters.get(host_id)
        if adapter is None:
            raise KeyError(f'unknown host adapter: {host_id}')
        return adapter

    def for_endpoint(self, endpoint):
        host_id = ENDPOINT_PROVIDER.get(endpoint)
        if host_id is None:
            raise KeyError(f'unknown endpoint: {endpoint}')
        return self.get(host_id)

    def clear_cache(self):
        for adapter in self._adapters.values():
            adapter.clear_cache()

    def detect_all(self, *, refresh=False, **detect_kwargs):
        return {
            host_id: adapter.detect(refresh=refresh, **detect_kwargs)
            for host_id, adapter in self._adapters.items()
        }

    def hook_statuses(self, *, data_dir=None, home=None, board=None):
        return {
            host_id: adapter.hook_status(data_dir=data_dir, home=home, board=board)
            for host_id, adapter in self._adapters.items()
        }

    def all_capabilities(self, *, board=None, data_dir=None):
        merged = {}
        for adapter in self._adapters.values():
            merged.update(adapter.capabilities(board=board, data_dir=data_dir))
        return {ep: merged[ep] for ep in ENDPOINTS if ep in merged}

    def endpoint_capabilities(self, endpoint, *, board=None, data_dir=None):
        """Return the capability dict for one of the seven `ENDPOINTS`."""
        adapter = self.for_endpoint(endpoint)
        caps = adapter.capabilities(board=board, data_dir=data_dir)
        return caps[endpoint]

    def endpoint_permission_tiers(self, endpoint, *, board=None, data_dir=None):
        """Read static permission tiers without loading a model catalog."""
        adapter = self.for_endpoint(endpoint)
        lookup = getattr(adapter, 'allowed_permission_tiers', None)
        if 'capabilities' not in vars(adapter) and callable(lookup):
            tiers = lookup(endpoint)
            if tiers is not None:
                return tiers
        caps = self.endpoint_capabilities(endpoint, board=board, data_dir=data_dir)
        return tuple(caps.get('permission_tiers') or ())

    def snapshot(
        self,
        *,
        board=None,
        data_dir=None,
        home=None,
        refresh=False,
        detect=True,
        **detect_kwargs,
    ):
        """Build the complete read-only `/api/hosts` payload for four hosts and seven endpoints."""
        hosts_out = {}
        endpoints_raw = {}
        for host_id in PROVIDERS:
            adapter = self._adapters[host_id]
            if detect:
                detection = adapter.detect(refresh=refresh, home=home, data_dir=data_dir, **detect_kwargs)
            else:
                detection = adapter.cached_detection()
            hooks = adapter.hook_status(data_dir=data_dir, home=home, board=board)
            caps = adapter.capabilities(board=board, data_dir=data_dir)
            hosts_out[host_id] = {
                'host': host_id,
                'display_name': adapter.display_name,
                'endpoints': list(adapter.endpoints),
                'detection': detection,
                'hooks': hooks,
                'capabilities': caps,
            }
            for ep in adapter.endpoints:
                endpoints_raw[ep] = {
                    'endpoint': ep,
                    'host': host_id,
                    'detection': (detection.get('endpoints') or {}).get(ep),
                    'hooks': hooks,
                    'capabilities': caps.get(ep),
                }
        endpoints_out = {ep: endpoints_raw[ep] for ep in ENDPOINTS if ep in endpoints_raw}
        return {
            'schema': 1,
            'hosts': hosts_out,
            'endpoints': endpoints_out,
        }


DEFAULT_REGISTRY = HostRegistry()


def default_probe_enabled(registry):
    """Whether a default `GET /api/hosts` request should run live CLI/App probing.

    Returns False only when using the untouched `DEFAULT_REGISTRY` under the
    isolated test guard or when `TATAI_HOST_PROBE=0` is set, so default calls
    to `/api/hosts` degrade gracefully without spawning real host commands.
    Injected registries (on `board.host_registry` or via patching `get_registry`)
    always probe normally.
    """
    if registry is not DEFAULT_REGISTRY:
        return True
    if os.environ.get('TATAI_HOST_PROBE') == '0':
        return False
    if os.environ.get('TATAI_TEST_GUARD_LOG'):
        return False
    return True


def get_registry():
    return DEFAULT_REGISTRY


def get_adapter(host_id):
    return DEFAULT_REGISTRY.get(host_id)


def adapter_for_endpoint(endpoint):
    return DEFAULT_REGISTRY.for_endpoint(endpoint)


def endpoint_capabilities(endpoint, *, board=None, data_dir=None):
    return DEFAULT_REGISTRY.endpoint_capabilities(endpoint, board=board, data_dir=data_dir)


def snapshot(*, board=None, data_dir=None, home=None, refresh=False, detect=True, **detect_kwargs):
    return DEFAULT_REGISTRY.snapshot(
        board=board,
        data_dir=data_dir,
        home=home,
        refresh=refresh,
        detect=detect,
        **detect_kwargs,
    )
