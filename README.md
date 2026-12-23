# docs-hub

A self-hosted Markdown library for people and AI agents. Bring your own folder structure. Share documents between clients through a common HTTP gateway or a local MCP bridge.

**여러 AI가 함께 쓰는 마크다운 문서 허브입니다.** 일반 문서의 이름과 폴더는 자유롭게 정할 수 있습니다. 프로젝트마다 대시보드에 표시할 문서를 선택하고, 문서별로 수정·추가·읽기 권한을 설정할 수 있습니다. [설치 및 예제](QUICKSTART.md)에서 시작하세요.

## Try it locally

Clone the repository and follow the [quickstart](QUICKSTART.md) to create a sample project token and run the gateway with Python or Docker Compose.

```sh
git clone https://github.com/zetqwj/docs-hub.git
cd docs-hub
```

## What you can build

- **A shared library.** Keep Markdown in a normal directory, with optional flat YAML frontmatter and Git history. Choose a project overview page or start with an empty folder.
- **Search and navigation.** Search titles and text with SQLite FTS5, browse links and use an optional Qdrant index with embedding and reranking services.
- **Reference cards.** Create sourced concept, entity and how-to pages in the optional `knowledge/` folder. See the [sample card](skills/knowledge-example/SKILL.md).
- **Collaboration.** Send messages with document or attachment references. Use project identities and explicit visibility settings to control access.
- **Files.** Upload supported originals up to 200 MiB, or fetch from a separately mounted read-only inbox. The owner dashboard offers file previews, project overviews and graphs.
- **Integrations.** Connect an MCP client to [26 stdio tools](mcp-bridge/README.md). A local HTTP/SSE profile exposes 22 tools. Optionally mirror content to SiYuan.
- **Recovery.** Inspect an authorized conflict diff, save a private draft and reconcile changes before publishing.
- **[docs-wiki](QUICKSTART.md#optional-docs-wiki).** Compile selected sources into linked pages. Browse the table of contents, follow citations and backlinks, discuss a page and compare revisions in the owner reader. Start with offline excerpts or configure a trusted model.

## Repository

| Path | Contents |
| --- | --- |
| [gateway](gateway/README.md) | Document API, owner UI, access controls, search and optional adapters |
| [mcp-bridge](mcp-bridge/INSTALL_GUIDE.md) | Python stdio server and client setup |
| [examples](examples/) | Local Compose stack and sample configuration |
| [deploy](deploy/README.md) | Private network templates, backup example and configuration checks |

The Python services require Python 3.11+ with SQLite FTS5 and timezone data. Install Git for automatic commits. The basic configuration uses the Python standard library. Optional services have separate requirements.

Read [Architecture](ARCHITECTURE.md) and [Security](SECURITY.md) before connecting other devices. The owner UI expects a trusted identity proxy. Keep it private.

## Tests

```sh
(cd gateway && PYTHONPATH=src:. python3 -B -W error -m unittest discover -s tests)
(cd mcp-bridge && PYTHONPATH=src python3 -B -W error -m unittest discover -s tests)
(cd deploy && python3 -B -W error -m unittest discover -s tests)
python3 -B deploy/validate_deploy_bundle.py
(cd gateway && PYTHONPATH=src:. python3 -B -m evals)
```

[MIT license](LICENSE)
