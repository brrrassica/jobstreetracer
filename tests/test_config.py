from __future__ import annotations

from jobstreetracer.config import load_config, update_searches


def test_load_config_resolves_paths_and_search(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[app]
output_dir = "out"
db_path = "state/jobs.db"
delay_seconds = 0
notify_max_jobs = 5

[[search]]
name = "test"
keywords = "data engineer"
where = "Jakarta"
max_pages = 2
daterange = 7
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("JOBSTREETRACER_DB", raising=False)
    monkeypatch.delenv("JOBSTREETRACER_OUTPUT_DIR", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    config = load_config(cfg)
    assert config.path == cfg.resolve()
    assert config.output_dir == (tmp_path / "out").resolve()
    assert config.db_path == (tmp_path / "state/jobs.db").resolve()
    assert config.delay_seconds == 0
    assert len(config.searches) == 1
    search = config.searches[0]
    assert search.name == "test"
    assert search.daterange == 7
    assert search.max_pages == 2
    assert search.sort == "Relevance"
    assert config.telegram_enabled is False
    assert config.telegram_chat_ids == []


def test_env_overrides_db(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[app]
db_path = "state/jobs.db"
[[search]]
keywords = "python"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("JOBSTREETRACER_DB", "override/jobs.db")
    config = load_config(cfg)
    assert config.db_path == (tmp_path / "override/jobs.db").resolve()
    assert config.searches[0].name == "python"


def test_multiple_telegram_chat_ids(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
[[search]]
keywords = "python"
""",
        encoding="utf-8",
    )
    monkeypatch.delenv("TELEGRAM_CHAT_IDS", raising=False)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "111, 222;333")
    config = load_config(cfg)
    assert config.telegram_chat_ids == ["111", "222", "333"]
    assert config.telegram_enabled is False  # no token set


def test_update_searches_rewrites_search_blocks_only(tmp_path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[app]\nlocale = "en-ID"\n# keep this comment\n\n'
        '[[search]]\nname = "old"\nkeywords = "old"\nsort = "Relevance"\n',
        encoding="utf-8",
    )
    parsed = update_searches(
        cfg,
        [
            {
                "name": "IoT Jobs",
                "keywords": "IoT",
                "where": "Jakarta",
                "sort": "ListedDate",
                "daterange": 3,
                "page_size": 30,
                "max_pages": 3,
                "enrich": True,
                "enabled": True,
            }
        ],
    )
    assert parsed[0].name == "IoT Jobs"

    from jobstreetracer.config import load_config

    monkeypatch_env = {
        "JOBSTREETRACER_OUTPUT_DIR": str(tmp_path / "out"),
        "JOBSTREETRACER_DB": str(tmp_path / "db.sqlite"),
    }
    import os

    for key, value in monkeypatch_env.items():
        os.environ[key] = value
    try:
        config = load_config(cfg)
    finally:
        for key in monkeypatch_env:
            os.environ.pop(key, None)
    assert [s.name for s in config.searches] == ["IoT Jobs"]
    assert config.searches[0].keywords == "IoT"
    assert config.searches[0].daterange == 3

    text = cfg.read_text(encoding="utf-8")
    assert "# keep this comment" in text  # [app] section preserved
    assert "name = \"old\"" not in text


def test_update_searches_refuses_empty(tmp_path) -> None:
    import pytest

    from jobstreetracer.config import ConfigError

    cfg = tmp_path / "config.toml"
    cfg.write_text("[app]\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        update_searches(cfg, [])
    with pytest.raises(ConfigError):
        update_searches(tmp_path / "missing.toml", [{"name": "x", "keywords": "y"}])


def test_load_config_allows_zero_searches(tmp_path, monkeypatch) -> None:
    """Searches come only from the PWA now; a config without [[search]] is valid."""
    cfg = tmp_path / "config.toml"
    cfg.write_text("[app]\nlocale = \"en-ID\"\n", encoding="utf-8")
    monkeypatch.setenv("JOBSTREETRACER_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("JOBSTREETRACER_DB", str(tmp_path / "db.sqlite"))
    config = load_config(cfg)
    assert config.searches == []


def test_default_config_template_has_no_example_search(tmp_path) -> None:
    from jobstreetracer.config import CONFIG_TEMPLATE, write_default_config

    # The template may mention [[search]] in comments, but must not ship an
    # active example search.
    active_blocks = [
        line for line in CONFIG_TEMPLATE.splitlines()
        if line.startswith("[[search]]")
    ]
    assert active_blocks == []
    target = write_default_config(tmp_path / "config.toml")
    monkeypatch_env = {
        "JOBSTREETRACER_OUTPUT_DIR": str(tmp_path / "out"),
        "JOBSTREETRACER_DB": str(tmp_path / "db.sqlite"),
    }
    import os

    for key, value in monkeypatch_env.items():
        os.environ[key] = value
    try:
        config = load_config(target)
    finally:
        for key in monkeypatch_env:
            os.environ.pop(key, None)
    assert config.searches == []


def test_update_searches_resolves_none_like_load_config(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text('[app]\nlocale = "en-ID"\n\n[[search]]\nname = "old"\nkeywords = "x"\n', encoding="utf-8")
    monkeypatch.setenv("JOBSTREETRACER_CONFIG", str(cfg))
    parsed = update_searches(None, [{"name": "New", "keywords": "k"}])
    assert [s.name for s in parsed] == ["New"]
    assert 'name = "New"' in cfg.read_text(encoding="utf-8")

def test_negative_daterange_normalized_to_none() -> None:
    from jobstreetracer.config import SearchConfig

    s = SearchConfig.from_dict({"keywords": "IoT", "daterange": -1})
    assert s.daterange is None
    s2 = SearchConfig.from_dict({"keywords": "IoT", "daterange": 0})
    assert s2.daterange is None
