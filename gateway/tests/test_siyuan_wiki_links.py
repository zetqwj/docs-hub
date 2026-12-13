"""Unit tests for Track-B-only `wiki://` -> SiYuan `((doc-id "label"))` link resolution."""

from __future__ import annotations

import unittest

from docs_gateway.adapters.siyuan_client import HttpSiYuanClient
from docs_gateway.adapters.siyuan_links import build_wiki_link_map, resolve_wiki_links_for_siyuan
from docs_gateway.adapters.siyuan_sync import SiYuanSyncAdapter
from tests.helpers import GatewayTestEnv
from tests.test_siyuan_http_and_poller import MockSiYuanState, start_mock_siyuan_server


class TestResolveWikiLinksUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.mapping = {
            "wiki://_shared/help/reference": "id-std",
            "wiki://_shared/help/reference.md": "id-std",
            "wiki://projects/demo-space/guides/intro": "id-base",
            "wiki://projects/demo-space/guides/intro.md": "id-base",
            "wiki://projects/demo-space/notes": "id-ws-dir",
            "wiki://projects/demo-space/notes/": "id-ws-dir",
            "wiki://projects/demo-space/notes/sample-guide": "id-inv",
            "wiki://projects/demo-space/notes/sample-guide.md": "id-inv",
            "wiki://projects/demo-space/articles/2611/tutorial": "id-article",
            "wiki://projects/demo-space/articles/2611/tutorial.md": "id-article",
        }

    def test_backtick_and_bare_wiki_links_convert_when_target_exists(self) -> None:
        src = (
            "---\n"
            "canonical_ref: wiki://projects/demo-space/articles/2611/tutorial\n"
            "superseded_by: wiki://projects/demo-space/guides/intro\n"
            "---\n\n"
            "- 기준: `wiki://_shared/help/reference`를 참조.\n"
            "- 조사: `wiki://projects/demo-space/notes/sample-guide.md` 생성.\n"
            "- 폴더: `wiki://projects/demo-space/notes/` 및 bare wiki://projects/demo-space/guides/intro.md)\n"
            "- 마크다운: [조사](wiki://projects/demo-space/notes/sample-guide.md:42)\n"
            "- 자기참조: `wiki://projects/demo-space/articles/2611/tutorial.md`\n"
        )
        out = resolve_wiki_links_for_siyuan(src, self.mapping, self_doc_id="id-article")

        # canonical_ref & self-link preserved (no self-loop)
        self.assertIn("canonical_ref: wiki://projects/demo-space/articles/2611/tutorial", out)
        self.assertIn("- 자기참조: `wiki://projects/demo-space/articles/2611/tutorial.md`", out)
        # superseded_by + backtick + bare + folder + markdown links converted
        self.assertIn('superseded_by: ((id-base "intro"))', out)
        self.assertIn('- 기준: ((id-std "reference"))를 참조.', out)
        self.assertIn('- 조사: ((id-inv "sample-guide")) 생성.', out)
        self.assertIn('- 폴더: ((id-ws-dir "notes")) 및 bare ((id-base "intro")))', out)
        self.assertIn('- 마크다운: ((id-inv "sample-guide")):42', out)

    def test_fenced_code_inline_commands_missing_and_other_schemes_untouched(self) -> None:
        src = (
            "```markdown\n"
            "wiki://projects/demo-space/guides/intro.md\n"
            "`wiki://_shared/help/reference`\n"
            "```\n\n"
            "~~~\n"
            "wiki://projects/demo-space/notes/sample-guide.md\n"
            "~~~\n\n"
            "- 명령어: `docs_read(\"wiki://projects/demo-space/guides/intro\")`\n"
            "- 미이관: `wiki://projects/demo-two/guides/intro` 및 bare wiki://projects/unmigrated/doc.md.\n"
            "- 타 스킴: `https://example.com/sample/demo-space/repo/sample`, "
            "`nas-inbox://demo-space/file.pdf`, `https://example.com/files/demo-space/`\n"
        )
        out = resolve_wiki_links_for_siyuan(src, self.mapping)
        self.assertEqual(out, src)
        self.assertNotIn("((", out)

    def test_footnotes_escaped_outside_fenced_and_inline_code(self) -> None:
        src = (
            "# Analysis Table\n\n"
            "- 항목 값[^S1] 및 복수 각주[^G1][^D2].\n"
            "- 인라인 코드 유지: `[^INLINE]` 및 정상 각주[^R01].\n"
            "- 링크+각주: `wiki://projects/demo-space/guides/intro`[^M00001]\n\n"
            "```markdown\n"
            "코드 펜스 내부 각주[^CODE1]\n"
            "[^CODE1]: 펜스 내부 정의는 원문 유지\n"
            "```\n\n"
            "~~~\n"
            "물결 펜스 내부 각주[^CODE2]\n"
            "[^CODE2]: 물결 펜스 정의 유지\n"
            "~~~\n\n"
            "[^S1]: [계산] 책 수량 합계[^G1]\n"
            "  [^G1]: 예제 목록 `wiki://_shared/help/reference`\n"
        )
        out = resolve_wiki_links_for_siyuan(src, self.mapping)

        self.assertIn(r"- 항목 값\[fn:S1] 및 복수 각주\[fn:G1]\[fn:D2].", out)
        self.assertIn(r"- 인라인 코드 유지: `[^INLINE]` 및 정상 각주\[fn:R01].", out)
        self.assertIn(r'- 링크+각주: ((id-base "intro"))\[fn:M00001]', out)
        self.assertIn("코드 펜스 내부 각주[^CODE1]\n[^CODE1]: 펜스 내부 정의는 원문 유지\n", out)
        self.assertIn("물결 펜스 내부 각주[^CODE2]\n[^CODE2]: 물결 펜스 정의 유지\n", out)
        self.assertIn(r"\[fn:S1]: [계산] 책 수량 합계\[fn:G1]", out)
        self.assertIn(r'  \[fn:G1]: 예제 목록 ((id-std "reference"))', out)

        # Also works when mapping is empty and doc has no wiki:// links at all
        no_wiki = "본문 각주[^R01]\n\n[^R01]: 정의\n"
        self.assertEqual(
            resolve_wiki_links_for_siyuan(no_wiki, {}),
            r"본문 각주\[fn:R01]" + "\n\n" + r"\[fn:R01]: 정의" + "\n",
        )


class TestTrackBSiYuanWikiLinksIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.env = GatewayTestEnv(git_enabled=True, enable_siyuan=False)
        self.mock_state = MockSiYuanState()
        self.server, self.base_url = start_mock_siyuan_server(self.mock_state)
        self.client = HttpSiYuanClient(base_url=self.base_url, api_token="test-siyuan-token")
        self.adapter = SiYuanSyncAdapter(
            self.env.state_dir / "links_siyuan.db",
            self.env.storage,
            self.client,
            debounce_seconds=5.0,
            clock=self.env.clock,
        )

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.env.cleanup()

    def test_readonly_mirrors_resolve_graph_links_while_track_a_and_private_remain_pure(self) -> None:
        rel_std = "_shared/help/reference.md"
        rel_inv = "projects/demo-space/notes/sample-guide.md"
        rel_article = "projects/demo-space/articles/2611/tutorial.md"
        rel_priv = "_private/secret_memo.md"

        article_raw = (
            "---\n"
            "canonical_ref: wiki://projects/demo-space/articles/2611/tutorial\n"
            "---\n\n"
            "- 표준: `wiki://_shared/help/reference`\n"
            "- 조사: `wiki://projects/demo-space/notes/sample-guide.md`\n"
            "- 코드: `https://example.com/sample/demo-space/repo/sample`\n"
            "```\n"
            "wiki://projects/demo-space/notes/sample-guide.md\n"
            "```\n"
        )
        priv_raw = (
            "# Private Memo\n"
            "- Ref: `wiki://_shared/help/reference`\n"
            "- Bare: wiki://projects/demo-space/notes/sample-guide.md\n"
        )
        self.env.storage.write_text(rel_std, "# Standards\n")
        self.env.storage.write_text(rel_inv, "# Investigation\n")
        self.env.storage.write_text(rel_article, article_raw)
        self.env.storage.write_text(rel_priv, priv_raw)

        # Pass 1: push all docs (article pushed before/with targets, then refresh + pass 2)
        r_article_1 = self.adapter.sync_track_a_to_siyuan(rel_article)
        r_std = self.adapter.sync_track_a_to_siyuan(rel_std)
        r_inv = self.adapter.sync_track_a_to_siyuan(rel_inv)
        r_priv = self.adapter.sync_track_a_to_siyuan(rel_priv)
        assert r_std.doc_id and r_inv.doc_id and r_article_1.doc_id and r_priv.doc_id

        # Private notebook MUST NOT appear in public wiki link map
        pub_map = build_wiki_link_map(self.client)
        self.assertFalse(any("_private" in k for k in pub_map))
        self.assertIn("wiki://_shared/help/reference", pub_map)

        # Pass 2: refresh map + force re-mirror public doc
        self.adapter.refresh_wiki_link_map()
        r_article_2 = self.adapter.sync_track_a_to_siyuan(rel_article, force=True)
        self.assertEqual(r_article_2.doc_id, r_article_1.doc_id)

        siyuan_article = self.mock_state.docs[r_article_1.doc_id]["markdown"]
        self.assertIn(f'- 표준: (({r_std.doc_id} "reference"))', siyuan_article)
        self.assertIn(f'- 조사: (({r_inv.doc_id} "sample-guide"))', siyuan_article)
        self.assertIn("`https://example.com/sample/demo-space/repo/sample`", siyuan_article)
        self.assertIn("```\nwiki://projects/demo-space/notes/sample-guide.md\n```", siyuan_article)
        self.assertEqual(self.mock_state.docs[r_article_1.doc_id]["attrs"]["custom-ro"], "true")

        # Track A remains 100% pure markdown (zero SiYuan ((...)) syntax)
        track_a_wl = self.env.storage.read_text(rel_article)
        self.assertEqual(track_a_wl, article_raw)
        self.assertNotIn("((", track_a_wl)

        # _private (read_only=False) remains 100% untouched even on forced re-sync
        self.adapter.sync_track_a_to_siyuan(rel_priv, force=True)
        siyuan_priv = self.mock_state.docs[r_priv.doc_id]["markdown"]
        self.assertEqual(siyuan_priv, priv_raw)
        self.assertNotIn("((", siyuan_priv)
        self.assertEqual(self.mock_state.docs[r_priv.doc_id]["attrs"]["custom-ro"], "false")

    def test_footnotes_escaped_only_on_readonly_mirrors_never_track_a_or_private(self) -> None:
        rel_pub = "clients/corp-isolated-a/notes/compare.md"
        rel_priv = "_private/footnote_diary.md"
        pub_raw = (
            "# Compare\n"
            "수치[^S1]와 표[^M00001]\n"
            "```\n"
            "[^KEEP]: inside fence\n"
            "```\n\n"
            "[^S1]: 출처 1\n"
            "[^M00001]: 출처 2\n"
        )
        priv_raw = "# Private\n내 메모[^P1]\n\n[^P1]: 개인 각주 유지\n"
        self.env.storage.write_text(rel_pub, pub_raw)
        self.env.storage.write_text(rel_priv, priv_raw)

        r_pub = self.adapter.sync_track_a_to_siyuan(rel_pub)
        r_priv = self.adapter.sync_track_a_to_siyuan(rel_priv)
        assert r_pub.doc_id and r_priv.doc_id

        # Public mirror (read_only=True): footnotes escaped outside code fence
        siyuan_pub = self.mock_state.docs[r_pub.doc_id]["markdown"]
        self.assertIn(r"수치\[fn:S1]와 표\[fn:M00001]", siyuan_pub)
        self.assertIn(r"\[fn:S1]: 출처 1", siyuan_pub)
        self.assertIn(r"\[fn:M00001]: 출처 2", siyuan_pub)
        self.assertIn("```\n[^KEEP]: inside fence\n```", siyuan_pub)
        self.assertEqual(self.mock_state.docs[r_pub.doc_id]["attrs"]["custom-ro"], "true")

        # Track A remains 100% pure original Markdown with footnotes intact
        self.assertEqual(self.env.storage.read_text(rel_pub), pub_raw)

        # _private (read_only=False) remains 100% untouched
        self.assertEqual(self.mock_state.docs[r_priv.doc_id]["markdown"], priv_raw)
        self.assertEqual(self.mock_state.docs[r_priv.doc_id]["attrs"]["custom-ro"], "false")


if __name__ == "__main__":
    unittest.main()
