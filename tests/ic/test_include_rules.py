# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The include rules.

A campaign file names other YAML files under `include:`, one path or a
list, relative to itself. The file run wins; an included file fills only
the keys still unset, each one whole; includes apply depth first, and in one
list the first listed wins. A path leaving campaigns/, a missing file and a
cycle are refused before anything runs; running an incomplete file names
what it lacks; `include` is never taken for a near miss of include_int or
include_floats.
"""
import os
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
import yaml

from fim.core.configuration.resolver import resolve
from fim.utils.config import ConfigValidationError

ROOT = Path(__file__).resolve().parents[2]
RUN = {"seed": 7, "num_injections": 10, "fault": "register", "target_registers": ["a0"],
       "fault_model": "single_bit_flip", "timeout": 30}
FIB = {"benchmark": "fibonacci",
       "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "hfim.yaml").write_text("template: t\n")
    (tmp_path / "campaigns").mkdir()
    return tmp_path


def write(repo: Path, rel: str, data) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data if isinstance(data, str) else yaml.safe_dump(data, sort_keys=False))
    return p


def load(path: Path):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return resolve(str(path))


# -- one path, a list, relative to the including file ---------------------------

def test_one_path_relative_to_the_including_file(repo):
    write(repo, "campaigns/fibonacci/fibonacci.yaml", FIB)
    c = write(repo, "campaigns/fibonacci/register.yaml", {"include": "fibonacci.yaml", **RUN})
    config = load(c)
    assert config["benchmark"] == "fibonacci"
    assert config["observable_outputs"]["variables"] == [{"name": "result"}]


def test_a_list_of_paths_relative_to_the_including_file(repo):
    write(repo, "campaigns/shared/board.yaml", {"crash_patterns": ["FATAL"]})
    write(repo, "campaigns/fibonacci/fibonacci.yaml", FIB)
    c = write(repo, "campaigns/fibonacci/register.yaml",
              {"include": ["fibonacci.yaml", "../shared/board.yaml"], **RUN})
    config = load(c)
    assert config["benchmark"] == "fibonacci" and config["crash_patterns"] == ["FATAL"]


# -- the top wins, an include fills unset keys only, whole ------------------------

def test_the_file_run_wins_over_its_includes(repo):
    write(repo, "campaigns/base.yaml", {**FIB, "seed": 1, "timeout": 99})
    c = write(repo, "campaigns/run.yaml", {"include": "base.yaml", **RUN})
    config = load(c)
    assert config["seed"] == 7 and config["timeout"] == 30


def test_an_include_fills_an_absent_or_empty_key_only(repo):
    write(repo, "campaigns/base.yaml", {**FIB, "detection_string": "DMR", "campaign_name": "b",
                                        "description": "from base", "num_workers": 3})
    c = write(repo, "campaigns/run.yaml", {"include": "base.yaml", **RUN,
                                           "detection_string": "", "campaign_name": None,
                                           "description": "mine", "num_workers": 0})
    config = load(c)
    # absent, None and "" are unset (the rule fim.yaml was merged by)...
    assert config["detection_string"] == "DMR" and config["campaign_name"] == "b"
    # ...a value, even a false one, is the file's own.
    assert config["description"] == "mine" and config["num_workers"] == 0


def test_a_key_is_filled_whole_never_merged(repo):
    write(repo, "campaigns/base.yaml", {**FIB, "observable_outputs": {
        "comparison": "exact", "variables": [{"name": "result"}, {"name": "total"}]}})
    c = write(repo, "campaigns/run.yaml", {"include": "base.yaml", **RUN, "observable_outputs": {
        "variables": [{"name": "checksum"}]}})
    config = load(c)
    assert config["observable_outputs"] == {"variables": [{"name": "checksum"}]}


# -- depth first, the closer file wins; siblings, the first listed wins -----------

def test_nested_includes_the_closer_file_wins(repo):
    write(repo, "campaigns/a/deep.yaml", {**FIB, "detection_string": "deep", "timeout": 5,
                                          "description": "deep"})
    write(repo, "campaigns/a/mid.yaml", {"include": "deep.yaml", "detection_string": "mid"})
    c = write(repo, "campaigns/run.yaml", {"include": "a/mid.yaml", **RUN})
    config = load(c)
    assert config["detection_string"] == "mid"        # mid beats what it includes
    assert config["description"] == "deep"            # deep fills what both left unset
    assert config["timeout"] == 30                    # the file run beats them all


def test_siblings_the_first_listed_wins(repo):
    write(repo, "campaigns/one.yaml", {**FIB, "detection_string": "one"})
    write(repo, "campaigns/two.yaml", {"detection_string": "two", "description": "two"})
    c = write(repo, "campaigns/run.yaml", {"include": ["one.yaml", "two.yaml"], **RUN})
    config = load(c)
    assert config["detection_string"] == "one" and config["description"] == "two"
    c = write(repo, "campaigns/run.yaml", {"include": ["two.yaml", "one.yaml"], **RUN})
    assert load(c)["detection_string"] == "two"


def test_a_first_sibling_wins_over_what_a_later_one_includes(repo):
    """Depth first, in list order: [a, b] where b includes c fills from a,
    then from b with c below it."""
    write(repo, "campaigns/c.yaml", {"detection_string": "c", "description": "c"})
    write(repo, "campaigns/b.yaml", {"include": "c.yaml", **FIB})
    write(repo, "campaigns/a.yaml", {"detection_string": "a"})
    c = write(repo, "campaigns/run.yaml", {"include": ["a.yaml", "b.yaml"], **RUN})
    config = load(c)
    assert config["detection_string"] == "a" and config["description"] == "c"


# -- refusals, before anything runs -----------------------------------------------

def test_a_path_leaving_campaigns_is_refused(repo):
    write(repo, "benchmarks/fibonacci/shared.yaml", FIB)
    c = write(repo, "campaigns/run.yaml", {"include": "../benchmarks/fibonacci/shared.yaml",
                                           **RUN})
    with pytest.raises(ConfigValidationError,
                       match=r"campaigns/run.yaml includes \.\./benchmarks/fibonacci/shared.yaml, "
                             r"which is benchmarks/fibonacci/shared.yaml, outside campaigns/"):
        load(c)


def test_an_absolute_path_outside_campaigns_is_refused(repo, tmp_path_factory):
    elsewhere = tmp_path_factory.mktemp("elsewhere") / "x.yaml"
    elsewhere.write_text(yaml.safe_dump(FIB))
    c = write(repo, "campaigns/run.yaml", {"include": str(elsewhere), **RUN})
    with pytest.raises(ConfigValidationError, match="outside campaigns/"):
        load(c)


def test_a_missing_file_is_refused_with_its_includer(repo):
    write(repo, "campaigns/a/mid.yaml", {"include": "nothere.yaml"})
    c = write(repo, "campaigns/run.yaml", {"include": "a/mid.yaml", **RUN, **FIB})
    with pytest.raises(ConfigValidationError,
                       match=r"campaigns/a/mid.yaml includes nothere.yaml, which does not exist "
                             r"\(campaigns/a/nothere.yaml\)"):
        load(c)


def test_an_included_file_that_is_not_yaml_is_refused_naming_it(repo):
    from fim.utils.config import ConfigError
    write(repo, "campaigns/broken.yaml", "{{ not yaml")
    c = write(repo, "campaigns/run.yaml", {"include": "broken.yaml", **RUN, **FIB})
    with pytest.raises(ConfigError, match=r"campaigns/broken.yaml \(included by "
                                          r"campaigns/run.yaml\): failed to parse YAML"):
        load(c)


def test_a_cycle_is_refused_naming_the_chain(repo):
    write(repo, "campaigns/a.yaml", {"include": "b.yaml"})
    write(repo, "campaigns/b.yaml", {"include": "a.yaml"})
    c = write(repo, "campaigns/run.yaml", {"include": "a.yaml", **RUN, **FIB})
    with pytest.raises(ConfigValidationError,
                       match="include cycle: campaigns/run.yaml -> campaigns/a.yaml -> "
                             "campaigns/b.yaml -> campaigns/a.yaml"):
        load(c)


def test_a_file_including_itself_is_a_cycle(repo):
    c = write(repo, "campaigns/run.yaml", {"include": "run.yaml", **RUN, **FIB})
    with pytest.raises(ConfigValidationError,
                       match="include cycle: campaigns/run.yaml -> campaigns/run.yaml"):
        load(c)


def test_a_diamond_is_not_a_cycle(repo):
    write(repo, "campaigns/d.yaml", FIB)
    write(repo, "campaigns/b.yaml", {"include": "d.yaml"})
    write(repo, "campaigns/c.yaml", {"include": "d.yaml"})
    c = write(repo, "campaigns/run.yaml", {"include": ["b.yaml", "c.yaml"], **RUN})
    assert load(c)["benchmark"] == "fibonacci"


@pytest.mark.parametrize("files,said", [
    ({"campaigns/a.yaml": {"include": "b.yaml"}, "campaigns/b.yaml": {"include": "a.yaml"}},
     "include cycle: campaigns/run.yaml -> campaigns/a.yaml -> campaigns/b.yaml -> "
     "campaigns/a.yaml"),
    ({"campaigns/a.yaml": {"include": "gone.yaml"}},
     "campaigns/a.yaml includes gone.yaml, which does not exist"),
    ({"campaigns/a.yaml": {"include": "../outside.yaml"}, "outside.yaml": FIB},
     "outside campaigns/"),
])
def test_hfim_run_refuses_before_anything_runs(repo, files, said):
    """`hfim run` stops at the resolution: no Build, no Golden, no result."""
    for rel, data in files.items():
        write(repo, rel, data)
    write(repo, "campaigns/run.yaml", {"include": "a.yaml", **RUN, **FIB})
    env = dict(os.environ, PYTHONPATH=str(ROOT), HFIM_HOME=str(repo / ".home"))
    r = subprocess.run([sys.executable, "-m", "fim.cli", "run", "campaigns/run.yaml", "--local"],
                       cwd=repo, capture_output=True, text=True, env=env, timeout=300)
    assert r.returncode != 0
    assert said in r.stdout + r.stderr
    for generated in ("build", "golden", "results", "benchmarks/fibonacci/build"):
        assert not (repo / generated).exists(), generated


# -- any YAML can be included; only a complete one runs ---------------------------

def test_an_incomplete_file_names_what_it_lacks(repo):
    c = write(repo, "campaigns/fibonacci/fibonacci.yaml", FIB)
    with pytest.raises(ConfigValidationError,
                       match="Missing required fields: fault_model, num_injections, seed, "
                             "target_types, timeout"):
        load(c)


def test_an_incomplete_file_is_includable(repo):
    write(repo, "campaigns/fibonacci/fibonacci.yaml", FIB)
    write(repo, "campaigns/fibonacci/register-keys.yaml", {k: v for k, v in RUN.items()
                                                          if k != "seed"})
    c = write(repo, "campaigns/run.yaml", {"include": ["fibonacci/fibonacci.yaml",
                                                       "fibonacci/register-keys.yaml"],
                                           "seed": 3})
    config = load(c)
    assert config["seed"] == 3 and config["benchmark"] == "fibonacci"


def test_an_included_key_is_checked_as_a_campaign_key_is(repo):
    write(repo, "campaigns/base.yaml", {**FIB, "num_injectionz": 5})
    c = write(repo, "campaigns/run.yaml", {"include": "base.yaml", **RUN})
    with pytest.raises(ConfigValidationError, match="unknown key 'num_injectionz' in "
                                                    "campaigns/base.yaml"):
        load(c)


def test_a_batch_file_cannot_be_included(repo):
    write(repo, "campaigns/batch.yaml", {"defaults": RUN, "campaigns": [FIB]})
    c = write(repo, "campaigns/run.yaml", {"include": "batch.yaml", **RUN, **FIB})
    with pytest.raises(ConfigValidationError, match="a batch file"):
        load(c)


# -- include is a directive, not a near miss --------------------------------------

def test_include_is_not_a_near_miss_of_include_int_or_include_floats(repo):
    write(repo, "campaigns/base.yaml", FIB)
    c = write(repo, "campaigns/run.yaml", {"include": "base.yaml", **RUN,
                                           "auto_registers": True, "target_registers": None,
                                           "include_int": True, "include_floats": False})
    config = load(c)
    assert "include" not in config
    assert config["include_int"] is True and config["include_floats"] is False


def test_a_real_near_miss_beside_include_is_still_refused(repo):
    write(repo, "campaigns/base.yaml", FIB)
    c = write(repo, "campaigns/run.yaml", {"include": "base.yaml", **RUN, "include_ints": True})
    with pytest.raises(ConfigValidationError, match="Did you mean 'include_int'"):
        load(c)


def test_include_takes_paths_only(repo):
    c = write(repo, "campaigns/run.yaml", {"include": [{"file": "base.yaml"}], **RUN, **FIB})
    with pytest.raises(ConfigValidationError, match="include: takes a file path"):
        load(c)


# -- a shared piece run on its own --------------------------------------------------

def test_running_a_shared_piece_names_the_campaigns_that_include_it(repo, capsys, monkeypatch):
    """`hfim run` on a file other campaigns include, which is no campaign of
    its own, names the campaigns to run instead, with or without --explain,
    rather than only what the file lacks."""
    from fim.cli import main
    write(repo, "campaigns/fibonacci/fibonacci.yaml", FIB)
    write(repo, "campaigns/fibonacci/register.yaml", {"include": "fibonacci.yaml", **RUN})
    write(repo, "campaigns/fibonacci/memory.yaml", {"include": ["fibonacci.yaml"], **RUN})
    monkeypatch.chdir(repo / "campaigns")
    said = ("campaigns/fibonacci/fibonacci.yaml is a file other campaigns include "
            "(campaigns/fibonacci/memory.yaml, campaigns/fibonacci/register.yaml), "
            "not a campaign of its own: run one of those.")
    assert main(["run", "fibonacci/fibonacci.yaml", "--explain"]) == 1
    out = capsys.readouterr().out
    assert said in out and "configuration: " in out
    try:
        rc = main(["run", "fibonacci/fibonacci.yaml", "--no-build", "--no-golden"])
    except SystemExit as e:                 # the campaign runner exits on a bad config
        rc = e.code
    assert rc != 0
    assert said in capsys.readouterr().out
