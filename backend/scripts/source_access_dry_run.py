"""列出待认领的隔离来源（设计 §4.1）：只读，不做任何写入。

升级到 0053_source_access_grants 后，存量连接和文件数据集都处于 quarantined，
任何人都看不到，直到同域管理员在“数据管理 → 待认领来源”或
POST /api/v2/source-access/quarantine/claims 认领。先用本脚本拿到清单：

    python scripts/source_access_dry_run.py --database-url "$DATABASE_URL"

suggested_owner_id 只是建议（仍激活的 editor/admin 创建者），不会自动生效。
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database-url", required=True)
    args = parser.parse_args()

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.models import load_all_models
    from app.services.source_access import quarantined_sources

    load_all_models()
    engine = create_engine(args.database_url)
    with sessionmaker(bind=engine)() as db:
        inventory = quarantined_sources(db)
        db.rollback()
    json.dump(inventory, sys.stdout, ensure_ascii=False, indent=2, default=str)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
