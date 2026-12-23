"""Unit tests for configuration loading, env/path resolution, bounds, and secret masking."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from fscout.config import (
    AppConfig,
    FilesConfig,
    LLMConfig,
    ScrapingConfig,
    SearchConfig,
    default_config_yaml,
    load_config,
    mask_secrets,
)


class TestAppConfigValidation:
    def test_extra_forbid_and_version_check(self) -> None:
        with pytest.raises(ValidationError):
            AppConfig.model_validate({"version": 2, "unknown_top": 1})

        with pytest.raises(ValidationError):
            AppConfig.model_validate({"version": 2, "llm": {"unknown_llm": "x"}})

        with pytest.raises(ValidationError):
            AppConfig.model_validate({"version": 2, "search": {"unknown_search": "x"}})

        with pytest.raises(ValidationError):
            AppConfig.model_validate({"version": 2, "scraping": {"unknown_scraping": True}})

        with pytest.raises(ValidationError):
            AppConfig.model_validate({"version": 2, "files": {"unknown_files": "x"}})

        with pytest.raises(ValidationError):
            AppConfig.model_validate({"version": 2, "department": {"unknown_dept": False}})

        with pytest.raises(ValidationError, match="Unsupported config version"):
            AppConfig(version=1)

    def test_invalid_providers_and_numeric_bounds_rejected(self) -> None:
        with pytest.raises(ValidationError):
            LLMConfig(provider="invalid_provider")  # type: ignore[arg-type]

        with pytest.raises(ValidationError):
            LLMConfig(temperature=-0.1)

        with pytest.raises(ValidationError):
            LLMConfig(temperature=2.5)

        with pytest.raises(ValidationError):
            LLMConfig(max_tokens=128)

        with pytest.raises(ValidationError):
            LLMConfig(request_timeout=0.0)

        with pytest.raises(ValidationError):
            LLMConfig(max_retries=11)

        with pytest.raises(ValidationError):
            SearchConfig(provider="google_invalid")  # type: ignore[arg-type]

        with pytest.raises(ValidationError):
            SearchConfig(max_results=0)

        with pytest.raises(ValidationError):
            SearchConfig(max_results=50)

        with pytest.raises(ValidationError):
            ScrapingConfig(dedup_scope="campus")  # type: ignore[arg-type]

        with pytest.raises(ValidationError):
            ScrapingConfig(browser_timeout=2)

        with pytest.raises(ValidationError):
            ScrapingConfig(max_concurrent_jobs=0)

        with pytest.raises(ValidationError):
            ScrapingConfig(max_concurrent_jobs=25)

        with pytest.raises(ValidationError):
            ScrapingConfig(max_html_bytes=500)

    def test_default_config_yaml_is_valid(self) -> None:
        raw = yaml.safe_load(default_config_yaml())
        assert isinstance(raw, dict)
        cfg = AppConfig.model_validate(raw)
        assert cfg.version == 2
        assert cfg.llm.provider == "openai"


class TestLoadConfigEnvAndPaths:
    def test_strict_missing_vs_non_strict(self, tmp_path: Path) -> None:
        missing = tmp_path / "sub" / "missing.yaml"
        with pytest.raises(FileNotFoundError, match="Configuration file not found"):
            load_config(missing, strict=True)

        cfg = load_config(missing, strict=False)
        assert cfg.version == 2
        assert cfg.config_dir == missing.parent.resolve()

    def test_empty_and_invalid_yaml_root(self, tmp_path: Path) -> None:
        empty_cfg = tmp_path / "empty.yaml"
        empty_cfg.write_text("# comment only\n", encoding="utf-8")
        loaded = load_config(empty_cfg, strict=True)
        assert loaded.version == 2
        assert loaded.config_dir == tmp_path.resolve()

        bad_cfg = tmp_path / "bad.yaml"
        bad_cfg.write_text("- item1\n- item2\n", encoding="utf-8")
        with pytest.raises(ValueError, match="YAML mapping"):
            load_config(bad_cfg, strict=True)

    def test_env_var_and_dotenv_precedence_with_defaults(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cwd_dir = tmp_path / "cwd_dir"
        cfg_dir = tmp_path / "cfg_dir"
        cwd_dir.mkdir()
        cfg_dir.mkdir()

        # CWD .env has lower priority than config_dir .env, and os.environ overrides both
        (cwd_dir / ".env").write_text(
            "FROM_DOTENV=from-cwd\nFROM_OS=from-cwd\nEMPTY_FALLBACK=\n",
            encoding="utf-8",
        )
        (cfg_dir / ".env").write_text(
            "FROM_DOTENV=from-config-env\nFROM_OS=from-config-env\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(cwd_dir)
        monkeypatch.setenv("FROM_OS", "from-os-environ")
        monkeypatch.delenv("UNSET_VAR", raising=False)
        monkeypatch.delenv("UNSET_NO_DEFAULT", raising=False)
        monkeypatch.delenv("FROM_DOTENV", raising=False)
        monkeypatch.delenv("EMPTY_FALLBACK", raising=False)

        cfg_file = cfg_dir / "config.yaml"
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "llm": {
                        "provider": "openai_compatible",
                        "model": "${UNSET_VAR:-gpt-4o-mini}",
                        "api_key": "${FROM_DOTENV:-fallback}",
                        "base_url": "${FROM_OS:-http://fallback}",
                        "azure_endpoint": "${UNSET_NO_DEFAULT}",
                    },
                    "search": {
                        "provider": "serper",
                        "api_key": "${EMPTY_FALLBACK:-serper-default}",
                    },
                }
            ),
            encoding="utf-8",
        )

        cfg = load_config(cfg_file, strict=True)
        assert cfg.llm.model == "gpt-4o-mini"
        assert cfg.llm.api_key == "from-config-env"
        assert cfg.llm.base_url == "from-os-environ"
        assert cfg.llm.azure_endpoint == ""
        assert cfg.search.api_key == "serper-default"

    def test_resolve_path_uses_config_dir_not_cwd(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg_dir = tmp_path / "workspace"
        other_cwd = tmp_path / "somewhere_else"
        cfg_dir.mkdir()
        other_cwd.mkdir()

        abs_output = (tmp_path / "abs_out" / "faculty.xlsx").resolve()
        cfg_file = cfg_dir / "config.yaml"
        cfg_file.write_text(
            yaml.safe_dump(
                {
                    "version": 2,
                    "files": FilesConfig(
                        data_dir="custom_data",
                        db_path="custom_data/state.db",
                        input_excel="inputs/universities.xlsx",
                        output_excel=str(abs_output),
                        schema_file="schemas/custom.json",
                        logs_dir="custom_data/logs",
                    ).model_dump(),
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.chdir(other_cwd)
        cfg = load_config(cfg_file, strict=True)
        assert cfg.data_dir == (cfg_dir / "custom_data").resolve()
        assert cfg.db_path == (cfg_dir / "custom_data" / "state.db").resolve()
        assert cfg.input_excel_path == (cfg_dir / "inputs" / "universities.xlsx").resolve()
        assert cfg.output_excel_path == abs_output
        assert cfg.schema_path == (cfg_dir / "schemas" / "custom.json").resolve()
        assert cfg.logs_dir_path == (cfg_dir / "custom_data" / "logs").resolve()


class TestMaskSecrets:
    def test_masks_api_keys_short_keys_and_url_userinfo(self) -> None:
        cfg = AppConfig(
            llm=LLMConfig(
                provider="azure",
                api_key="sk-1234567890ab",
                base_url="https://user:supersecret@proxy.example.edu:8443/v1?x=1",
                azure_endpoint="https://tokenonly@myazure.openai.azure.com/",
            ),
            search=SearchConfig(
                provider="serper",
                api_key="short",
                bing_api_key="123456",
            ),
        )

        masked = mask_secrets(cfg)
        assert masked["llm"]["api_key"] == "sk***********ab"
        assert masked["llm"]["base_url"] == "https://user:****@proxy.example.edu:8443/v1?x=1"
        assert masked["llm"]["azure_endpoint"] == "https://****@myazure.openai.azure.com/"
        assert masked["search"]["api_key"] == "****"
        assert masked["search"]["bing_api_key"] == "****"

        # Original model remains intact
        assert cfg.llm.api_key == "sk-1234567890ab"
        assert "supersecret" in cfg.llm.base_url

    def test_preserves_empty_secrets_and_plain_urls(self) -> None:
        cfg = AppConfig(
            llm=LLMConfig(api_key="", base_url="https://api.deepseek.com/v1"),
            search=SearchConfig(api_key="", bing_api_key=""),
        )
        masked = mask_secrets(cfg)
        assert masked["llm"]["api_key"] == ""
        assert masked["llm"]["base_url"] == "https://api.deepseek.com/v1"
        assert masked["search"]["api_key"] == ""
        assert masked["search"]["bing_api_key"] == ""


def test_workspace_fixtures_and_offline_guard(
    tmp_workspace: Path,
    sample_config: AppConfig,
    sample_schema: object,
    state_store: object,
) -> None:
    import socket

    from fscout.schema import Schema
    from fscout.store import StateStore

    assert (tmp_workspace / "config.yaml").is_file()
    assert (tmp_workspace / "schema.json").is_file()
    assert sample_config.config_dir == tmp_workspace.resolve()
    assert sample_config.db_path == (tmp_workspace / "data" / "fscout.db").resolve()
    assert isinstance(sample_schema, Schema)
    assert isinstance(state_store, StateStore)
    assert state_store.status_summary()["total"] == 0

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError, match="Offline test suite blocked"):
            sock.connect(("93.184.216.34", 80))
    finally:
        sock.close()


class TestProviderPresetsAndEnvWriter:
    def test_provider_presets_generate_valid_config_yaml(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fscout.config import PROVIDER_PRESETS, default_config_yaml, get_provider_preset

        monkeypatch.delenv("LLM_MODEL", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)

        for name in PROVIDER_PRESETS:
            preset = get_provider_preset(name)
            monkeypatch.delenv(preset.api_key_env, raising=False)
            cfg_path = tmp_path / f"{name}.yaml"
            cfg_path.write_text(default_config_yaml(provider=name), encoding="utf-8")
            loaded = load_config(cfg_path, strict=True)
            assert loaded.llm.provider == preset.provider
            assert loaded.llm.model == preset.default_model
            assert loaded.llm.base_url == preset.default_base_url

        with pytest.raises(ValueError, match="Unknown provider preset"):
            get_provider_preset("not-a-provider")

    def test_write_env_file_creates_updates_and_sets_permissions(self, tmp_path: Path) -> None:
        import os
        import stat

        from fscout.config import write_env_file

        env_file = tmp_path / ".env"
        env_file.write_text("# comment\nKEEP_ME=hello\nOPENAI_API_KEY=old\n", encoding="utf-8")

        write_env_file(env_file, {"OPENAI_API_KEY": "sk-new-secret", "CUSTOM_NOTE": "has space #1"})
        text = env_file.read_text(encoding="utf-8")
        assert "# comment" in text
        assert "KEEP_ME=hello" in text
        assert "OPENAI_API_KEY=sk-new-secret" in text
        assert 'CUSTOM_NOTE="has space #1"' in text
        assert "OPENAI_API_KEY=old" not in text

        if os.name == "posix":
            mode = stat.S_IMODE(env_file.stat().st_mode)
            assert mode == 0o600

        with pytest.raises(ValueError, match="Invalid environment variable name"):
            write_env_file(env_file, {"123BAD": "x"})
        with pytest.raises(ValueError, match="cannot contain newlines"):
            write_env_file(env_file, {"GOOD_KEY": "line1\nline2"})


