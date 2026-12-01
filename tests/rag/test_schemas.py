"""ChunkMetadata 数据结构单元测试"""
from rag.schemas import ChunkMetadata


class TestChunkMetadata:
    def test_from_dict_roundtrip(self):
        original = ChunkMetadata(
            source_type="financial_filings",
            source_path="/data/filing.pdf",
            source_hash="h2",
            title="季度报告",
            date=None,
            symbols=["000001"],
            tags=["财报"],
            chunk_index=5,
            ingested_at="2026-08-07T12:00:00",
        )
        d = original.to_dict()
        restored = ChunkMetadata.from_dict(d)
        assert restored.source_type == original.source_type
        assert restored.source_hash == original.source_hash
        assert restored.symbols == original.symbols
        assert restored.date is None
        assert restored.chunk_index == 5
        assert restored.tags == original.tags
