"""Guard rails around the repo Pitstop edits."""

import subprocess
import sys

import pytest
from test_heal_offline import ScriptedLLM, hyp, sandbox  # noqa: F401

from pitstop.heal import heal
from pitstop.llm import LLM, Ledger
from pitstop.target import Edit, EditError, EvalError, Target


@pytest.fixture()
def glob_target(tmp_path):
    root = tmp_path / "agent"
    (root / "agent").mkdir(parents=True)
    (tmp_path / "outside.py").write_text("SECRET = 1\n", encoding="utf-8")
    (root / "agent" / "main.py").write_text("LIMIT = 1\n", encoding="utf-8")
    (root / ".gitignore").write_text(".pitstop/\n__pycache__/\n", encoding="utf-8")
    (root / "pitstop.toml").write_text(
        '[target]\nname = "demo"\neval_cmd = ["{python}", "-c", "pass"]\neditable = ["agent/*.py"]\n', encoding="utf-8")
    for cmd in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "-A"],
                ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "v0"]):
        subprocess.run(["git", *cmd], cwd=root, check=True)
    return Target(root, model="fake", python=sys.executable)


def test_revert_covers_files_matched_by_a_glob(glob_target):
    glob_target.apply([Edit("agent/main.py", "LIMIT = 1", "LIMIT = 2")])
    assert "LIMIT = 2" in glob_target.diff()
    glob_target.revert()
    assert glob_target.diff() == ""


def test_glob_matched_sources_are_shown_to_the_model(glob_target):
    assert "### agent/main.py (EDITABLE)" in glob_target.source_bundle()


@pytest.mark.parametrize("path", ["agent/../../outside.py", "agent\\..\\..\\outside.py"])
def test_edits_cannot_leave_the_repo(glob_target, path):
    with pytest.raises(EditError, match="not editable"):
        glob_target.apply([Edit(path, "SECRET = 1", "SECRET = 2")])
    assert (glob_target.root.parent / "outside.py").read_text(encoding="utf-8") == "SECRET = 1\n"


def test_editing_a_missing_file_is_reported_to_the_model(glob_target):
    with pytest.raises(EditError, match="does not exist"):
        glob_target.apply([Edit("agent/new.py", "x", "y")])


def test_untracked_files_cannot_be_edited(glob_target):
    ignored = glob_target.root / "agent" / "local.py"
    ignored.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(EditError, match="tracked files"):
        glob_target.apply([Edit("agent/local.py", "X = 1", "X = 2")])
    assert ignored.read_text(encoding="utf-8") == "X = 1\n"


@pytest.mark.parametrize("content", ["b'{}'", "b'[]'", "b'{'", "bytes([255])"])
def test_unusable_eval_results_raise_eval_error(glob_target, content):
    glob_target.eval_cmd = ["{python}", "-c", f"import sys; open(sys.argv[1], 'wb').write({content})".replace("{", "{{").replace("}", "}}"), "{out}"]
    with pytest.raises(EvalError):
        glob_target.evaluate("run", "baseline")


def test_eval_command_without_results_raises_eval_error(glob_target):
    with pytest.raises(EvalError):
        glob_target.evaluate("run", "baseline")


def test_hanging_tests_count_as_a_failure(glob_target, monkeypatch):
    glob_target.test_cmd = ["{python}", "-c", "pass"]

    def hang(cmd, env=None, timeout=0):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(glob_target, "_run", hang)
    assert glob_target.run_tests() == (False, "tests timed out after 600s")


def test_patch_that_crashes_the_evals_is_rejected_and_reverted(sandbox):  # noqa: F811
    sandbox.test_cmd = None
    crash = {"edits": [{"file": "scout/agent.py", "search": "MAX_STEPS = 10", "replace": "MAX_STEPS = undefined_name"}],
             "summary": "breaks the import"}
    llm = LLM("claude-sonnet-4.6", Ledger(5.0), client=ScriptedLLM([hyp("step cap"), crash]))
    run = heal(sandbox, llm, max_rounds=1, tries_per_round=1)
    assert run.attempts[0]["outcome"] == "rejected"
    assert "evals crashed" in run.attempts[0]["reason"]
    assert run.final == run.baseline
    assert sandbox.git("status", "--porcelain") == ""
