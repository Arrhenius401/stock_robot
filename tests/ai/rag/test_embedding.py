"""Embedding 提供者抽象与实现单元测试"""
import pytest

from stock_robot.ai.rag.embedding import (
    KeywordFallbackProvider,
    create_embedding_provider,
)


class TestCreateEmbeddingProvider:
    @pytest.fixture(autouse=True)
    def _reset_shared_provider(self, monkeypatch):
        """每次测试前清空共享缓存，避免用例间相互污染。"""
        monkeypatch.setattr("stock_robot.ai.rag.embedding._shared_provider", None)

    def test_falls_back_to_keyword_on_import_error(self, mocker):
        mocker.patch(
            "stock_robot.ai.rag.embedding.SentenceTransformersProvider.__init__",
            side_effect=ImportError("not available"),
        )
        provider = create_embedding_provider()
        assert isinstance(provider, KeywordFallbackProvider)

    def test_model_is_loaded_only_when_first_embedding_is_requested(self, mocker):
        constructions: list[str] = []

        def fake_model(name: str):
            constructions.append(name)
            return mocker.MagicMock()

        mocker.patch("stock_robot.ai.rag.embedding.SentenceTransformer", side_effect=fake_model)
        provider = create_embedding_provider()
        create_embedding_provider()
        assert constructions == []
        provider.embed(["首次检索"])
        provider.embed(["第二次检索"])
        assert constructions == ["BAAI/bge-small-zh"]
