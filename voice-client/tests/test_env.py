import os

from cielink_asr.env import load_project_env


def test_load_project_env_keeps_explicit_values(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("CIELINK_TEST_FILE=file\nCIELINK_TEST_EXISTING=file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CIELINK_TEST_EXISTING", "process")
    monkeypatch.delenv("CIELINK_TEST_FILE", raising=False)

    assert load_project_env() == env_file
    assert os.environ["CIELINK_TEST_FILE"] == "file"
    assert os.environ["CIELINK_TEST_EXISTING"] == "process"


def test_load_project_env_searches_parent_directories(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("CIELINK_TEST_PARENT=parent\n", encoding="utf-8")
    child = tmp_path / "voice-client"
    child.mkdir()
    monkeypatch.chdir(child)
    monkeypatch.delenv("CIELINK_TEST_PARENT", raising=False)

    assert load_project_env() == env_file
    assert os.environ["CIELINK_TEST_PARENT"] == "parent"
