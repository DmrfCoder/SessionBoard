"""App-mode installation, immutable runtime switching, rollback, and legacy migration."""

from tatai.install.app_installer import (
    AppInstallError,
    assemble_bundle,
    assemble_bundle_payload,
    assemble_bundle_plugins,
    assemble_bundle_python,
    create_local_python_shim,
    detect_macho_architectures,
    install_or_upgrade_from_bundle,
    python_runtime_manifest,
    read_bundle_manifests,
    read_runtime_status,
    rollback_app_runtime,
    stage_python_runtime,
    verify_python_runtime,
)
from tatai.install.migration import (
    MigrationError,
    migrate_legacy_to_app,
    rollback_app_to_legacy,
)

__all__ = [
    'AppInstallError',
    'MigrationError',
    'assemble_bundle',
    'assemble_bundle_payload',
    'assemble_bundle_plugins',
    'assemble_bundle_python',
    'create_local_python_shim',
    'detect_macho_architectures',
    'install_or_upgrade_from_bundle',
    'migrate_legacy_to_app',
    'python_runtime_manifest',
    'read_bundle_manifests',
    'read_runtime_status',
    'rollback_app_runtime',
    'rollback_app_to_legacy',
    'stage_python_runtime',
    'verify_python_runtime',
]
