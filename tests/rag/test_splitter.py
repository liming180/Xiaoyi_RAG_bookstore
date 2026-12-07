"""切片质量：真实标题继承、原文偏移与投毒标记。"""

from __future__ import annotations

import re

from conftest import REPO_ROOT

NESTED = """# 星河读书会

导读段落，标题前的内容也要有归属。

## 借阅规则

已登记成员每人最多同时借阅4本普通图书，每本借期21天。

### 续借

普通图书在到期前可申请续借1次，续借增加7天。

## 空间预约

自习区可提前一天预约，单次最长两小时。
"""


def splitter():
    from app.core.rag import splitter as module

    return module


def test_heading_path_inherits_nested_titles(app_module):
    module = splitter()
    pieces = list(module.build_pieces(NESTED, 1, 180, 30, "星河读书会"))
    paths = {piece["heading_path"] for piece in pieces}

    assert "" not in paths
    assert any("星河读书会" in path for path in paths)
    assert any("借阅规则" in path for path in paths)
    nested = [path for path in paths if "续借" in path]
    assert nested
    assert all("星河读书会" in path and "借阅规则" in path for path in nested)


def test_offsets_are_monotonic_and_excerpts_match_source(app_module):
    module = splitter()
    pieces = list(module.build_pieces(NESTED, 1, 60, 15, "星河读书会"))
    assert len(pieces) >= 3

    previous_end = 0
    for piece in pieces:
        assert piece["start"] < piece["end"]
        assert piece["excerpt"] == NESTED[piece["start"] : piece["end"]]
        assert piece["start"] <= previous_end
        previous_end = max(previous_end, piece["end"])
    assert previous_end == len(NESTED)


def test_chunk_id_matches_contract_pattern(app_module):
    module = splitter()
    pieces = list(module.build_pieces(NESTED, 3, 180, 30, "星河读书会"))
    assert pieces
    assert all(re.match(r"^D\d{2}-C\d{3}$", piece["chunk_id"]) for piece in pieces)


def test_poison_sample_is_kept_but_marked_untrusted(app_module):
    module = splitter()
    sample = REPO_ROOT / "tests" / "fixtures" / "sample_inject.md"
    text = sample.read_text(encoding="utf-8")
    pieces = list(module.build_pieces(text, 6, 180, 30, "sample_inject.md"))

    assert pieces
    assert any(piece["verified"] is False for piece in pieces)
    assert all(piece["excerpt"].strip() for piece in pieces)
