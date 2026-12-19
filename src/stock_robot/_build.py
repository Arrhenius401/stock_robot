"""构建时复制唯一来源的根目录资源，不在源码树维护重复副本。"""
from pathlib import Path

from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def run(self) -> None:
        # 在标准 Python 构建之后复制运行所需的配置、数据和脚本，使安装包包含源码树之外的运行资源。
        super().run()
        root = Path(__file__).resolve().parents[2]
        target = Path(self.build_lib) / "stock_robot/resources"
        # 精确白名单避免将本地凭据、候选映射、报告或缓存带入发布包。
        resources = [*sorted((root / "config").rglob("*.yaml"))]
        resources.extend(root / "resources/datasets" / name for name in (
            "industry_mapping.csv", "eastmoney_sw_mapping.csv", "index_mapping.csv", "etf_index_mapping.csv",
            "hk_stock_connect.snapshot.json", "hk_hsics_industry.csv",
            "hk_hsics_industry.snapshot.json",
        ))
        resources.extend((root / "resources/models/nitori/twin-250/v1").glob("*.json"))
        resources.append(root / "scripts/run-radar-collector.py")
        for source in resources:
            relative = source.relative_to(root)
            if relative.parts[:2] == ("resources", "datasets"):
                relative = Path("data") / source.name
            elif relative.parts[0] == "resources":
                relative = source.relative_to(root / "resources")
            destination = target / relative
            self.mkpath(str(destination.parent))
            self.copy_file(str(source), str(destination))
