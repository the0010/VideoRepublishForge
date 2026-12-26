"""Public API for LinguaForge's local component management core.

Exports are loaded on demand so dependency-free tools can import the resolver,
catalog, and package installer without importing network providers or requests.
"""

from __future__ import annotations

from importlib import import_module


_EXPORT_MODULES = {
    "COMPONENT_CATALOG": ".catalog",
    "get_component_spec": ".catalog",
    "iter_component_specs": ".catalog",
    "read_active_package_info": ".installer",
    "ArtifactCandidate": ".models",
    "ComponentCandidate": ".models",
    "ComponentKind": ".models",
    "ComponentSpec": ".models",
    "HealthState": ".models",
    "InstalledFileInfo": ".models",
    "InstalledPackageInfo": ".models",
    "InstalledPackageOrigin": ".models",
    "LicenseInfo": ".models",
    "OperationPhase": ".models",
    "OperationSnapshot": ".models",
    "RequiredFile": ".models",
    "ResolutionDiagnostic": ".models",
    "ResolvedComponent": ".models",
    "ResolutionSource": ".models",
    "SourceKind": ".models",
    "candidate_package_identity": ".models",
    "BUNDLED_FALLBACK_MANIFEST_PATH": ".providers",
    "DEFAULT_TIMEOUT": ".providers",
    "BundledFallbackManifestProvider": ".providers",
    "ComponentVersionChoice": ".providers",
    "FallbackConsentRequired": ".providers",
    "FallbackManifestProvider": ".providers",
    "ManifestValidationError": ".providers",
    "OfficialSourceProvider": ".providers",
    "ProviderError": ".providers",
    "ProviderHTTPError": ".providers",
    "ProviderIntegrityError": ".providers",
    "ProviderResponseError": ".providers",
    "parse_sha256_checksum": ".providers",
    "ComponentResolver": ".resolver",
    "configured_component_resolver": ".resolver",
    "resolve_component": ".resolver",
    "ComponentService": ".service",
    "ComponentServiceError": ".service",
    "InvalidOperationStateError": ".service",
    "OperationNotFoundError": ".service",
    "ComponentUpdateAssessment": ".update_assessment",
    "UpdateDisposition": ".update_assessment",
    "assess_component_update": ".update_assessment",
    "RUNTIME_CATALOG_ERROR": ".runtime_catalog",
    "RUNTIME_COMPONENT_SPECS": ".runtime_catalog",
    "RUNTIME_PROFILES": ".runtime_catalog",
    "RUNTIME_PROFILES_BY_COMPONENT_ID": ".runtime_catalog",
    "RuntimeCatalogError": ".runtime_catalog",
    "RuntimeProfile": ".runtime_catalog",
    "RuntimeWheel": ".runtime_catalog",
    "get_runtime_profile": ".runtime_catalog",
    "load_runtime_catalog": ".runtime_catalog",
    "runtime_download_links": ".runtime_catalog",
    "runtime_profile_for_component": ".runtime_catalog",
    "PackageLease": ".package_leases",
    "acquire_package_lease": ".package_leases",
    "try_acquire_exclusive_package_lease": ".package_leases",
    "SPEECH_MODEL_BY_COMPONENT_ID": ".speech_models",
    "SPEECH_MODEL_BY_ID": ".speech_models",
    "SPEECH_MODEL_CATALOG_ERROR": ".speech_models",
    "SPEECH_MODEL_COMPONENT_SPECS": ".speech_models",
    "SPEECH_MODEL_ENTRIES": ".speech_models",
    "SpeechModelCatalogEntry": ".speech_models",
    "SpeechModelCatalogError": ".speech_models",
    "SpeechModelFile": ".speech_models",
    "SpeechModelIntegrityError": ".speech_models",
    "get_speech_model_entry": ".speech_models",
    "load_speech_model_catalog": ".speech_models",
    "resolve_speech_model": ".speech_models",
    "resolved_model_revision": ".speech_models",
    "speech_model_entry_for_component": ".speech_models",
    "validate_model_directory": ".speech_models",
    "validate_resolved_model_directory": ".speech_models",
}

__all__ = tuple(_EXPORT_MODULES)


def __getattr__(name: str):
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
