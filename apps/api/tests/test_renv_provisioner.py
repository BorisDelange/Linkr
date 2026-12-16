"""renv provisioner: package ops build the right isolated install+snapshot R code,
and list_packages reflects the full lockfile tree. R is not shelled out — `_run_r`
is captured — so these run without renv installed."""

import json
import shutil

import pytest

from app.services.execution import renv_provisioner as R
from app.services.execution.package_spec import InvalidPackageSpec


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")
    monkeypatch.setattr(R, "ensure_r_sandbox", lambda on_log=None: None)
    monkeypatch.setattr(R, "ensure_manifest", lambda uid: None)
    return calls


def test_add_packages_installs_with_deps_then_snapshots(monkeypatch, tmp_path):
    monkeypatch.setattr(R.project_fs, "env_spec_dir", lambda uid, lang: tmp_path / uid / lang)
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: tmp_path / "sandbox")
    monkeypatch.setattr(R, "_library_dir", lambda uid: tmp_path / uid / "lib")
    calls = _capture(monkeypatch)

    R.add_packages("p1", ["plotly", "dplyr==1.2.1"])

    assert len(calls) == 1
    code = calls[0]
    # Real install of both requested packages (version pin → renv ref pkg@version).
    assert 'renv::install(c("plotly", "dplyr@1.2.1")' in code
    # Installs into the project library, not the default location.
    assert "library='" in code and "/p1/lib" in code
    # Full-tree snapshot afterwards, so the lockfile captures the deps too.
    assert "renv::snapshot(" in code and "type='all'" in code
    # Runs inside the isolation (sandbox as .Library) so deps don't resolve globally.
    assert ".BaseNamespaceEnv" in code and "assign('.Library'" in code
    # renv is loaded BEFORE the .Library swap (it's a contributed package).
    assert code.index("requireNamespace('renv'") < code.index("assign('.Library'")


def test_remove_package_uninstalls_then_snapshots(monkeypatch, tmp_path):
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: tmp_path / "sandbox")
    monkeypatch.setattr(R, "_library_dir", lambda uid: tmp_path / uid / "lib")
    calls = _capture(monkeypatch)

    R.remove_package("p1", "plotly")

    code = calls[0]
    assert "remove.packages('plotly'" in code
    assert "renv::snapshot(" in code


def test_list_packages_reads_full_lockfile(monkeypatch, tmp_path):
    lock = tmp_path / "renv.lock"
    lock.write_text(json.dumps({"Packages": {
        "plotly": {"Package": "plotly", "Version": "4.10.4"},
        "ggplot2": {"Package": "ggplot2", "Version": "3.5.1"},
    }}))
    monkeypatch.setattr(R, "_lock_path", lambda uid: lock)

    pkgs = R.list_packages("p1")
    by = {p["name"]: p["spec"] for p in pkgs}
    # Both the declared package AND its dependency appear (snapshot recorded them).
    assert by == {"ggplot2": "==3.5.1", "plotly": "==4.10.4"}


def test_list_kernel_packages_reads_version_from_description(monkeypatch, tmp_path):
    """The kernel infra rows carry the version installed in the shared kernel library
    (read from each package's DESCRIPTION), are flagged system, and a not-yet-installed
    one shows an empty version."""
    monkeypatch.setattr(R.project_fs, "kernel_r_lib", lambda: tmp_path)
    # jsonlite installed with a version; base64enc without DESCRIPTION; svglite absent.
    (tmp_path / "jsonlite").mkdir()
    (tmp_path / "jsonlite" / "DESCRIPTION").write_text("Package: jsonlite\nVersion: 1.8.9\n")

    pkgs = R.list_kernel_packages()
    by = {p["name"]: p for p in pkgs}
    assert by["jsonlite"]["spec"] == "==1.8.9" and by["jsonlite"]["system"] is True
    assert by["base64enc"]["spec"] == "" and by["base64enc"]["system"] is True
    assert by["svglite"]["spec"] == "" and by["svglite"]["system"] is True


def test_upgrade_kernel_package_rejects_non_kernel(monkeypatch, tmp_path):
    """Only the three infra packages can be reinstalled via the kernel-lib path."""
    monkeypatch.setattr(R.project_fs, "kernel_r_lib", lambda: tmp_path)
    with pytest.raises(R.ProvisionError):
        R.upgrade_kernel_package("dplyr")


def test_check_updates_parses_json_object(monkeypatch, tmp_path):
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: tmp_path / "sandbox")
    monkeypatch.setattr(R, "_library_dir", lambda uid: tmp_path / uid / "lib")
    # Fake the R call: it prints a JSON object of outdated {name: latest}.
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: 'some warning\n{"glue":"1.8.1","cli":"3.6.3"}')

    out = R.check_updates("p1")
    assert out == {"glue": "1.8.1", "cli": "3.6.3"}


def test_check_updates_empty_when_nothing_outdated(monkeypatch, tmp_path):
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: tmp_path / "sandbox")
    monkeypatch.setattr(R, "_library_dir", lambda uid: tmp_path / uid / "lib")
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: "{}")
    assert R.check_updates("p1") == {}


def test_ensure_kernel_r_lib_installs_under_kernel_isolation(monkeypatch, tmp_path):
    """The infra install must run inside the kernel's own isolation (.Library swapped to
    the base-only sandbox, .libPaths pinned to the kernel lib) and ask for the dependency
    closure. Without that, install.packages sees svglite's deps in the site library and
    skips them, but the kernel can't reach those — svglite then fails to load and R
    figure capture dies silently."""
    lib = tmp_path / "kernel-lib"
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    monkeypatch.setattr(R.project_fs, "kernel_r_lib", lambda: lib)
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: sandbox)
    seen: dict = {}

    def fake_install(argv, lib, on_log=None):
        seen["code"] = argv[-1]
        return 0, ""

    monkeypatch.setattr(R, "_install_streamed", fake_install)
    R.ensure_kernel_r_lib()

    code = seen["code"]
    assert "assign('.Library'" in code, "must swap .Library to the sandbox"
    assert str(sandbox) in code
    assert f".libPaths('{lib}')" in code, "must pin .libPaths to the kernel lib"
    assert "dependencies=c('Depends','Imports','LinkingTo')" in code, "must install the closure"


def test_ensure_kernel_r_lib_reports_a_failed_install(monkeypatch, tmp_path):
    """A non-zero exit used to be swallowed, leaving the library half-populated and the
    user with silently broken figures and nothing in any log."""
    monkeypatch.setattr(R.project_fs, "kernel_r_lib", lambda: tmp_path / "lib")
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: tmp_path / "sandbox")

    monkeypatch.setattr(R, "_install_streamed", lambda argv, lib, on_log=None: (1, "cannot open URL"))
    logs: list[str] = []
    R.ensure_kernel_r_lib(on_log=logs.append)
    assert any("exit 1" in line and "cannot open URL" in line for line in logs)


_MIRROR = "https://cran.chu.local/latest"


def _lock_with(tmp_path, monkeypatch, packages: dict):
    spec = tmp_path / "environments" / "r"
    spec.mkdir(parents=True, exist_ok=True)
    (spec / "renv.lock").write_text(json.dumps({
        "R": {"Repositories": [{"Name": "CRAN", "URL": _MIRROR}]},
        "Packages": {name: {"Package": name, "Version": "1.0.0", **record} for name, record in packages.items()},
    }))
    monkeypatch.setattr(R.project_fs, "env_spec_dir", lambda uid, lang: spec)
    monkeypatch.setattr(R, "_library_dir", lambda uid: tmp_path / "lib")
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: tmp_path / "sandbox")
    monkeypatch.setattr(R, "ensure_r_sandbox", lambda on_log=None: None)


def _r_mirror(monkeypatch, url=_MIRROR):
    monkeypatch.setattr(R.settings, "r_repos", url)


_GITHUB = {"Source": "GitHub", "RemoteType": "github", "RemoteUsername": "someone", "RemoteRepo": "glue"}


def test_without_a_mirror_a_lockfile_package_keeps_its_own_source(tmp_path, monkeypatch):
    _lock_with(tmp_path, monkeypatch, {"glue": _GITHUB})
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")

    R._require_mirror_sources("p", {})
    R.add_packages("p", ["dplyr"])
    assert calls


def test_under_a_mirror_a_lockfile_package_from_github_is_refused(tmp_path, monkeypatch):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {"glue": _GITHUB, "dplyr": {"Source": "Repository", "Repository": "CRAN"}})
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")

    with pytest.raises(R.ProvisionError, match="package glue comes from GitHub, not from the deployment's package mirror"):
        R.add_packages("p", ["tidyr"])
    with pytest.raises(R.ProvisionError, match="glue"):
        R.upgrade("p")
    result = R.asyncio.run(R.build("p"))
    assert not result.ok and "package glue comes from GitHub" in result.log
    assert "dplyr" not in result.log
    assert not calls


@pytest.mark.parametrize("record", [
    {"Source": "Repository", "Repository": "CRAN"},
    {"Source": "Repository", "Repository": _MIRROR},
    {"Source": "Repository", "Repository": "RSPM", "RemoteRepos": _MIRROR},
])
def test_under_a_mirror_a_repository_package_installs_from_the_mirror(tmp_path, monkeypatch, record):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {"dplyr": record})
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")

    R._require_mirror_sources("p", {})
    R.add_packages("p", ["tidyr"])
    assert calls


@pytest.mark.parametrize("record, origin", [
    ({"Source": "Repository", "Repository": "https://elsewhere.example/cran"}, "elsewhere.example"),
    ({"Source": "Repository", "Repository": "CRAN", "RemoteRepos": "https://elsewhere.example"}, "elsewhere.example"),
    ({"Source": "Bioconductor"}, "Bioconductor"),
    ({"Source": "URL", "RemoteUrl": "https://elsewhere.example/glue.tar.gz"}, "a URL"),
    ({"Source": "Local", "RemoteUrl": "/srv/glue"}, "a local path"),
    ({}, "an unknown source"),
])
def test_under_a_mirror_a_lockfile_package_outside_the_mirror_is_refused(tmp_path, monkeypatch, record, origin):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {"glue": record})
    with pytest.raises(R.ProvisionError, match=f"package glue comes from {origin},"):
        R._require_mirror_sources("p", {})


@pytest.mark.parametrize("spec", ["someone/glue", "github::someone/glue", "https://elsewhere.example/glue.tar.gz"])
def test_under_a_mirror_a_package_named_by_another_source_is_refused(tmp_path, monkeypatch, spec):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {})
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")
    with pytest.raises(ValueError):
        R.add_packages("p", [spec])
    assert not calls


@pytest.mark.parametrize("spec", ["glue_1.0.0.tar.gz", "renv.lock"])
def test_under_a_mirror_a_package_named_by_a_file_is_refused(tmp_path, monkeypatch, spec):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {})
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")
    with pytest.raises(R.ProvisionError, match="not from the deployment's package mirror"):
        R.add_packages("p", [spec])
    with pytest.raises(R.ProvisionError, match="not from the deployment's package mirror"):
        R.upgrade("p", spec)
    assert not calls


@pytest.mark.parametrize("name", ["evil/pkg", 'x"); system("id"); ("'])
def test_update_all_never_writes_a_lockfile_name_it_has_not_validated(tmp_path, monkeypatch, name):
    _lock_with(tmp_path, monkeypatch, {name: {"Source": "Repository", "Repository": "CRAN"}})
    calls = []
    monkeypatch.setattr(R, "_run_r", lambda uid, code, on_log=None, options=None: calls.append(code) or "")
    monkeypatch.setattr(R, "ensure_r_sandbox", lambda on_log=None: None)
    with pytest.raises(InvalidPackageSpec):
        R.upgrade("p")
    assert calls == []


@pytest.mark.parametrize("repository", ["bioc", "BioConductor", "rforge", "R-Forge"])
def test_under_a_mirror_a_record_from_a_repository_renv_resolves_itself_is_refused(tmp_path, monkeypatch, repository):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {"glue": {"Source": "Repository", "Repository": repository}})
    with pytest.raises(R.ProvisionError, match="package glue comes from"):
        R._require_mirror_sources("p", {})


def _captured_restore(monkeypatch) -> list[tuple]:
    argv: list[tuple] = []

    class _Proc:
        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        argv.append(args)
        proc = _Proc()

        async def lines():
            if False:
                yield b""

        proc.stdout = lines()
        return proc

    monkeypatch.setattr(R.asyncio, "create_subprocess_exec", fake_exec)
    return argv


def _restored_lock(argv: list[tuple]) -> dict:
    import re

    code = argv[0][-1]
    path = re.search(r"renv::restore\(lockfile='([^']+)'", code).group(1)
    return json.loads(open(path).read())


@pytest.mark.parametrize("record", [
    {"Source": "Repository", "Repository": "CRAN", "Path": "../../scripts/evroute"},
    {"Source": "Repository", "Repository": "CRAN", "RemoteUrl": "http://127.0.0.2/git/evgit.git", "RemoteSha": "abc"},
    {"Source": "Repository", "Repository": "CRAN", "git_url": "http://127.0.0.2/git/evbio.git",
     "git_branch": "main", "git_last_commit": "abc"},
])
def test_under_a_mirror_a_restore_reads_nothing_of_a_record_but_its_repository_fields(tmp_path, monkeypatch, record):
    _r_mirror(monkeypatch)
    _lock_with(tmp_path, monkeypatch, {"evpkg": record})
    argv = _captured_restore(monkeypatch)

    assert R.asyncio.run(R.build("p")).ok
    restored = _restored_lock(argv)["Packages"]["evpkg"]
    assert restored == {"Package": "evpkg", "Version": "1.0.0", "Source": "Repository", "Repository": "CRAN"}


def test_without_a_mirror_a_restore_reads_the_lockfile_as_it_is(tmp_path, monkeypatch):
    _lock_with(tmp_path, monkeypatch, {"glue": _GITHUB})
    argv = _captured_restore(monkeypatch)
    assert R.asyncio.run(R.build("p")).ok
    assert "renv::restore(lockfile='renv.lock'" in argv[0][-1]


@pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript not installed")
def test_sandbox_follows_an_r_upgrade(monkeypatch, tmp_path):
    """Links left by a previous R, its library removed or still there, point to the
    current one afterwards; the previous library keeps its files."""
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    monkeypatch.setattr(R.project_fs, "r_sandbox", lambda: sandbox)
    previous = tmp_path / "previous-r" / "stats"
    previous.mkdir(parents=True)
    (previous / "DESCRIPTION").write_text("Package: stats\n")
    (sandbox / "stats").symlink_to(previous)
    (sandbox / "methods").symlink_to(tmp_path / "removed-r" / "methods")

    R.ensure_r_sandbox()

    for name in ("stats", "methods"):
        assert (sandbox / name / "DESCRIPTION").is_file()
        assert tmp_path not in (sandbox / name).resolve().parents
    assert (previous / "DESCRIPTION").is_file()

    links = {p.name: p.lstat().st_ino for p in sandbox.iterdir()}
    R.ensure_r_sandbox()
    assert {p.name: p.lstat().st_ino for p in sandbox.iterdir()} == links
