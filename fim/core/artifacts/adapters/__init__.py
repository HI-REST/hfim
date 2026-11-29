# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Adapters of the ports in inputs.py for a campaign repository on this
machine, and `service_for()`, which every hfim caller uses to get the
StalenessService for a campaign file."""
from pathlib import Path
from typing import Optional

from ..hashing import ContentHasher
from ..inputs import ProcessEnvironment
from ..staleness import PlanRequest, StalenessService
from ..store import LocalArtifactStore
from ..workspace import WorkspaceArtifactStore, workspace_root
from .board import BoardYaml
from .config import RepoBuildOutputs, RepoConfigLoader, hash_cache_file, repository_root
from .sdk import SdkProgram, SdkToolchain
from .simulator import PackageSimulator
from .template import TemplateProgram, TemplateToolchain


class _ByBuild:
    """Dispatch a port to the template or the SDK adapter, by whether the
    repository's hfim.yaml declares its own `build:`."""

    def __init__(self, template, sdk):
        self.template, self.sdk = template, sdk

    def _pick(self, lc):
        build = lc.template.get("build")
        return self.template if isinstance(build, str) and build.strip() else self.sdk

    def __getattr__(self, name):
        def call(lc, *a, **kw):
            return getattr(self._pick(lc), name)(lc, *a, **kw)
        return call


def golden_root(root: Path, golden_dir: Optional[str], benchmark: str) -> Path:
    """Where Goldens live. `golden_dir` (Neutral) moves the benchmark's
    Golden directory: golden/<benchmark>/<key>/ becomes <golden_dir>/<key>/."""
    if not golden_dir:
        return root / "golden"
    d = Path(str(golden_dir))
    d = d if d.is_absolute() else Path.cwd() / d
    return d.parent if d.name == benchmark else d


class _Store(LocalArtifactStore):
    """The local store, with the golden root a campaign's golden_dir sets."""

    def __init__(self, root: Path, loader: RepoConfigLoader, campaign: Path):
        super().__init__(root)
        self._loader, self._campaign = loader, campaign
        self._rooted = False

    def _root(self) -> None:
        if not self._rooted:
            lc = self._loader.load(self._campaign)
            self.golden_root = golden_root(self.root, lc.results.golden_dir, lc.benchmark)
            self._rooted = True

    def golden_dir(self, benchmark, key):
        self._root()
        return super().golden_dir(benchmark, key)

    def golden_records(self, benchmark):
        self._root()
        return super().golden_records(benchmark)

    def legacy_goldens(self, benchmark):
        self._root()
        return super().legacy_goldens(benchmark)


class _WorkspaceStore(WorkspaceArtifactStore):
    """The store of a Run Tree on a Server: Goldens and Builds are shared by
    Record Key in the Workspace (HFIM_WORKSPACE). A campaign's own
    golden_dir still moves its Goldens, inside the Run Tree."""

    def __init__(self, root: Path, workspace: Path, loader: RepoConfigLoader, campaign: Path):
        super().__init__(root, workspace)
        self._loader, self._campaign = loader, campaign
        self._rooted = False

    def _root(self) -> None:
        if not self._rooted:
            lc = self._loader.load(self._campaign)
            if lc.results.golden_dir:
                self.golden_root = golden_root(self.root, lc.results.golden_dir, lc.benchmark)
            self._rooted = True

    def golden_dir(self, benchmark, key):
        self._root()
        return super().golden_dir(benchmark, key)

    def golden_records(self, benchmark):
        self._root()
        return super().golden_records(benchmark)

    def legacy_goldens(self, benchmark):
        self._root()
        return super().legacy_goldens(benchmark)


class _CachedLoader(RepoConfigLoader):
    def __init__(self):
        self._cache = {}

    def load(self, campaign):
        key = str(Path(campaign).resolve())
        if key not in self._cache:
            self._cache[key] = super().load(Path(campaign))
        return self._cache[key]


def service_for(campaign, *, persist_cache: bool = True,
                hasher: Optional[ContentHasher] = None) -> StalenessService:
    """The StalenessService for one campaign file on this machine. A caller
    that keys many campaigns (`hfim golden list`) passes one hasher, so a
    file is read once for all of them."""
    from fim import __version__
    campaign = Path(campaign)
    root = repository_root(campaign)
    if hasher is None:
        hasher = ContentHasher(hash_cache_file(root) if persist_cache else None)
    environment = ProcessEnvironment()
    loader = _CachedLoader()
    workspace = workspace_root()
    store = (_WorkspaceStore(root, workspace, loader, campaign) if workspace is not None
             else _Store(root, loader, campaign))
    return StalenessService(
        loader=loader,
        program=_ByBuild(TemplateProgram(), SdkProgram(environment=environment)),
        toolchain=_ByBuild(TemplateToolchain(environment, hasher), SdkToolchain(hasher)),
        outputs=RepoBuildOutputs(),
        simulator=PackageSimulator(hasher, __version__),
        board=BoardYaml(),
        environment=environment,
        store=store,
        hasher=hasher,
        core_version=__version__,
    )


__all__ = ["PlanRequest", "golden_root", "repository_root", "service_for"]
