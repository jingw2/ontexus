# test_data/knowledge/

S1 “可靠接入”验收用的合成输入（供应链场景）。全部由 `generate.py` 按固定 seed 生成，不含任何真实企业数据；生成的文件不入库，只提交 `manifest.json`（每个文件的 SHA256、字节数和每个验收 case 的期望）。

```bash
python test_data/knowledge/generate.py /tmp/knowledge      # 生成输入
python test_data/knowledge/generate.py --write-manifest    # 改了生成逻辑后重写 manifest
```

| case | 文件 | 验收什么 |
|---|---|---|
| structured-over-preview | orders.csv | 10001 行，超过预览上限也不能少读 |
| structured-cross-batch-duplicate | orders_duplicates.csv | 同一行在两个 1000 行批次里各出现一次，全局去重后 2000 行 |
| same-head-different-tail | same-head-a.bin / -b.bin | 前 4096 字节相同、尾部不同，摘要必须不同 |
| json-multiple-arrays | delivery_events.json | 两个数组（25 + 7 条）都不能丢 |
| xml-namespace | delivery_events.xml | 默认命名空间下的 30 个 event |
| pdf-tail-evidence | contract.pdf | 关键条款只在第 12 页 |
| text-tail-evidence | memo.txt | 关键事实在第 4000 个字符之后 |
| docx-table | supplier_terms.docx | 3 行数据的表格 |
| contract-conflict | contracts.json | 同一供应商 30 天和 60 天两份有效期重叠的合同 |
| supplier-same-name | suppliers.csv | 同名但编号不同的两个供应商，不能自动合并 |

校验：`backend/tests/knowledge/test_fixture_manifest.py`。
