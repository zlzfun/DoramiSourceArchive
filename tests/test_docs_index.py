"""文档守卫(issue #210):索引覆盖 / 断链 / 状态词表 / L0 体量 / plans 文件名。实现在 scripts/check_docs.py。"""
from __future__ import annotations

import importlib.util
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_check_docs():
    path = os.path.join(ROOT, "scripts", "check_docs.py")
    spec = importlib.util.spec_from_file_location("check_docs", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_docs_guard_passes():
    check_docs = _load_check_docs()
    errors = check_docs.run(ROOT)
    assert errors == [], "\n".join(errors)


def test_docs_guard_catches_broken_link(tmp_path):
    """反向对照:守卫会咬人——伪造一个仓库快照里加一条断链。"""
    check_docs = _load_check_docs()
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "AGENTS.md").write_text("# x\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "README.md").write_text("- [a.md](./a.md)\n", encoding="utf-8")
    (docs / "a.md").write_text("[gone](./missing.md)\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    errors = check_docs.run(str(tmp_path))
    assert any(e.startswith("link: docs/a.md") for e in errors), errors
    assert not any(e.startswith("index:") for e in errors), errors


def _fake_repo(tmp_path, readme: str, files: dict[str, str]):
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "AGENTS.md").write_text("# x\n", encoding="utf-8")
    (tmp_path / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "README.md").write_text(readme, encoding="utf-8")
    for rel, body in files.items():
        p = docs / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return str(tmp_path)


def test_index_guard_rejects_substring_and_same_name(tmp_path):
    """反向对照(codex R1-4):只提到 `foo-plan.md` 不算收录 `plan.md`;链到 a/x.md 不算收录 b/x.md;删掉索引行必须报错。"""
    check_docs = _load_check_docs()
    root = _fake_repo(
        tmp_path,
        "- [foo-plan.md](./foo-plan.md)\n- [x](./a/x.md)\n",
        {"foo-plan.md": "# a\n", "plan.md": "# b\n", "a/x.md": "# c\n", "b/x.md": "# d\n"},
    )
    errors = check_docs.run(root)
    assert any(e.startswith("index: docs/plan.md") for e in errors), errors
    assert any(e.startswith("index: docs/b/x.md") for e in errors), errors
    assert not any("docs/foo-plan.md" in e or "docs/a/x.md" in e for e in errors), errors


def test_index_guard_accepts_backtick_whole_name_only(tmp_path):
    check_docs = _load_check_docs()
    root = _fake_repo(tmp_path, "| `x_sources.md` | 覆盖 |\n", {"x_sources.md": "# a\n", "sources.md": "# b\n"})
    errors = check_docs.run(root)
    assert not any("docs/x_sources.md" in e for e in errors), errors
    assert any(e.startswith("index: docs/sources.md") for e in errors), errors


def test_link_guard_sees_titled_and_reference_links(tmp_path):
    """反向对照(codex R1-5):带 title 的行内链接与引用式定义都要查。"""
    check_docs = _load_check_docs()
    root = _fake_repo(
        tmp_path,
        "- [a.md](./a.md)\n- [b.md](./b.md)\n",
        {"a.md": '[gone](./missing-1.md "说明")\n', "b.md": "[gone][ref]\n\n[ref]: ./missing-2.md\n"},
    )
    errors = check_docs.run(root)
    assert any(e == "link: docs/a.md -> ./missing-1.md" for e in errors), errors
    assert any(e == "link: docs/b.md -> ./missing-2.md" for e in errors), errors


def test_index_guard_bare_backtick_only_covers_same_directory(tmp_path):
    """反向对照(codex 复检 R1-4):README 里裸文件名的反引号只算收录同目录文件,不算其它目录的同名文件。"""
    check_docs = _load_check_docs()
    root = _fake_repo(tmp_path, "- `x.md` 与 `a/y.md`\n", {"x.md": "# a\n", "b/x.md": "# b\n", "a/y.md": "# c\n", "b/y.md": "# d\n"})
    errors = check_docs.run(root)
    assert any(e.startswith("index: docs/b/x.md") for e in errors), errors
    assert any(e.startswith("index: docs/b/y.md") for e in errors), errors
    assert not any("docs/x.md" in e or "docs/a/y.md" in e for e in errors), errors


def test_link_guard_ignores_code_examples(tmp_path):
    """反向对照(codex 复检 R1-5):行内代码与围栏代码块里的链接语法不是链接,不得误报。"""
    check_docs = _load_check_docs()
    root = _fake_repo(
        tmp_path,
        "- [a.md](./a.md)\n",
        {"a.md": '示例 `[t](p "title")` 与\n\n```md\n[x](./nope.md)\n[ref]: ./nope2.md\n```\n'},
    )
    errors = check_docs.run(root)
    assert not any(e.startswith("link:") for e in errors), errors


def test_frontend_mcp_tools_manifest_matches_live_fastmcp_and_metering(tmp_path):
    """运行时对账守卫（Wave 3 F11，置于 LIGHT_TESTS 以便仅改前端/文档的 PR 在 backend-light 同样执行）：
    前端 frontend/src/utils/mcpTools.js 中的工具、Prompt、必填/可选参数、只读注解、交付计量归组
    及匿名公开技能包 GET 路由与真实运行的 FastMCP / FastAPI 实例 100% 一致。"""
    import asyncio
    from pathlib import Path
    import re
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.skill_router import router as skill_only_router
    from mcp_server import build_mcp_app
    from services import token_usage
    from storage.impl.db_storage import DatabaseStorage

    repo_root = Path(ROOT)
    js_src = (repo_root / "frontend" / "src" / "utils" / "mcpTools.js").read_text(encoding="utf-8")

    pub_subpath = re.search(r"PUBLIC_SKILL_SUBPATH\s*=\s*'([^']+)'", js_src).group(1)
    public_skill_path = f"/api{pub_subpath}"

    def _extract_js_entries(section_text: str) -> dict[str, tuple[list[str], list[str]]]:
        entries: dict[str, tuple[list[str], list[str]]] = {}
        pattern = re.compile(
            r"name:\s*'([^']+)'[\s\S]*?requiredParams:\s*\[([^\]]*)\][\s\S]*?optionalParams:\s*\[([^\]]*)\]"
        )
        for m in pattern.finditer(section_text):
            name = m.group(1)
            req = re.findall(r"'([^']+)'", m.group(2))
            opt = re.findall(r"'([^']+)'", m.group(3))
            entries[name] = (req, opt)
        return entries

    groups_part, prompts_rest = js_src.split("export const MCP_PROMPTS =", 1)
    prompts_part = prompts_rest.split("export const MCP_CLIENT_FORMATS =", 1)[0]
    fe_tools = _extract_js_entries(groups_part)
    fe_prompts = _extract_js_entries(prompts_part)
    assert len(fe_tools) == 13
    assert len(fe_prompts) == 4

    sink = DatabaseStorage(db_url=f"sqlite:///{tmp_path / 'wave3_parity.db'}")
    mcp = build_mcp_app(sink)

    live_tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert set(fe_tools) == set(live_tools)
    for tname, (fe_req, fe_opt) in fe_tools.items():
        lt = live_tools[tname]
        assert lt.annotations is not None
        assert lt.annotations.readOnlyHint is True
        assert lt.annotations.destructiveHint is False
        assert lt.annotations.idempotentHint is True
        assert lt.annotations.openWorldHint is False
        schema = lt.inputSchema or {}
        live_props = list((schema.get("properties") or {}).keys())
        live_req = list(schema.get("required") or [])
        live_opt = [p for p in live_props if p not in set(live_req)]
        assert fe_req == live_req, f"{tname} required mismatch: {fe_req} != {live_req}"
        assert fe_opt == live_opt, f"{tname} optional mismatch: {fe_opt} != {live_opt}"
        if tname != "list_sources":
            ch = token_usage.mcp_channel(tname)
            assert ch == f"mcp:{tname}"
            assert token_usage.channel_group(ch) == token_usage.GROUP_MCP == "mcp"

    live_prompts = {p.name: p for p in asyncio.run(mcp.list_prompts())}
    assert set(fe_prompts) == set(live_prompts)
    for pname, (fe_req, fe_opt) in fe_prompts.items():
        lp = live_prompts[pname]
        args = lp.arguments or []
        live_req = [a.name for a in args if a.required]
        live_opt = [a.name for a in args if not a.required]
        assert fe_req == live_req, f"Prompt {pname} required mismatch"
        assert fe_opt == live_opt, f"Prompt {pname} optional mismatch"

    skill_app = FastAPI()
    skill_app.include_router(skill_only_router)
    with TestClient(skill_app) as client:
        resp_get = client.get(public_skill_path)
        assert resp_get.status_code == 200
        assert resp_get.headers.get("content-type", "").startswith("application/zip")
        resp_post = client.post(public_skill_path)
        assert resp_post.status_code == 405

