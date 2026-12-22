# Third-party notices

Synedara is built on the third-party software below. Each is used unmodified, under its own licence.

| component | used as | pin | licence | source |
|---|---|---|---|---|
| Hindsight | engine (upstream image; source as the `hindsight/` submodule) | `v1.3.0` (`937886199e0e3443f41f4d8180a16b12cc95c547`) | MIT | https://github.com/vectorize-io/hindsight |
| Ollama | embeddings service image | `ollama/ollama@sha256:4dea9fb511947e24a84237bb636b0203abcb2ff0d3fbc7b4ff865deb91362131` (0.32.5) | MIT | https://github.com/ollama/ollama |
| Keycloak | OAuth server image | `quay.io/keycloak/keycloak@sha256:831330513f55695572286e521f94fcd3c7e285250ed5b848090265a33192f669` | Apache-2.0 | https://github.com/keycloak/keycloak |
| agentgateway | MCP edge image | `ghcr.io/agentgateway/agentgateway@sha256:efd79355b89094a8225a9db465d9a01dc656b377f0bab458761b935a13231d29` | Apache-2.0 | https://github.com/agentgateway/agentgateway |
| Hindsight engine image | engine container (API, MCP, admin UI, embedded Postgres) | `ghcr.io/vectorize-io/hindsight:1.3.0@sha256:469ca4b49bf3863ec383cc0c509483bb58180def7c6ae0e6a592dc27369c9ff5` | MIT | https://github.com/vectorize-io/hindsight |
| Caddy | gateway image | `caddy:2.11.6-alpine@sha256:d44355d3c2149dc580ce2cac735955d1c08d3d00882c30489c241aa51a5c10d9` | Apache-2.0 (`LICENSE` at tag `v2.11.6`) | https://github.com/caddyserver/caddy |
| nomic-embed-text | embedding model, pulled into the embeddings service | weights `sha256:970aa74c0a90ef7482477cf803618e776e173c007bf957f635f1015bfcfef0e6` (`SYNEDARA_EMBEDDINGS_MODEL_DIGEST` in `stack/images.env`) | Apache-2.0 (`ollama show --license nomic-embed-text`, Ollama 0.32.5) | https://ollama.com/library/nomic-embed-text |

The engine image bundles three models used in-process (`hindsight/docker/standalone/Dockerfile:427-436` at
v1.3.0):
- `hindsight-ai/hs-rerank-1` (revision `927f5be3`), the default local reranker (`SYNEDARA_RERANKER_PROVIDER=local`).
  It ships no licence file in the image; upstream states MIT for it (`hindsight/README.md:371`,
  `hindsight/hindsight-docs/docs/developer/models.mdx`).
- `BAAI/bge-small-en-v1.5` (revision `5c38ec7c`), upstream's default embeddings, unused by Synedara. MIT: its model
  card in the image says so.
- `google/embeddinggemma-2` (revision `f9972ac2`), the knowledge banks' embeddings, unused while Synedara keeps
  knowledge banks off (`HINDSIGHT_API_ENABLE_KB=false`, `stack/compose.yaml`). Apache-2.0: its model card in the
  image says so.

Each image's own base distribution carries further components under their own licences.

---

## Hindsight

MIT License

Copyright (c) 2025 Vectorize AI, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
