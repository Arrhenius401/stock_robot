from utils.config import Config


class TestConfig:
    def test_set_updates_value_and_persists(self, tmp_path):
        cfg = Config(config_dir=tmp_path)
        cfg.set("llm.provider", "claude")
        assert cfg.get("llm.provider") == "claude"
        cfg2 = Config(config_dir=tmp_path)
        assert cfg2.get("llm.provider") == "claude"

    def test_disclaimer_flag_defaults_to_false(self, tmp_path):
        cfg = Config(config_dir=tmp_path)
        assert cfg.data["data"]["disclaimer_accepted"] is False

class TestPushConfig:
    def test_legacy_wecom_credentials_not_loaded(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            "push:\n  wecom:\n    secret: old-secret\n  email:\n    smtp_user: user@example.com\n",
            encoding="utf-8",
        )
        config = Config(config_dir=tmp_path)
        assert config.get("push.wecom") is None
        assert config.get("push.email.smtp_user") == "user@example.com"

def test_output_budget_defaults_to_auto_without_overwriting_existing_integer(tmp_path):
    config = Config(config_dir=tmp_path)
    assert config.get("llm.max_tokens") is None
    config.set("llm.max_tokens", 2000)
    assert Config(config_dir=tmp_path).get("llm.max_tokens") == 2000
    config.set("llm.max_tokens", None)
    assert Config(config_dir=tmp_path).get("llm.max_tokens") is None
