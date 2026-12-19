# lancedb-suite installed

Local long-term memory for your agent: LanceDB storage, Ollama embeddings, hybrid search.

**Easiest next step: ask your agent.** In a chat, say:

> Set up lancedb-suite for me.

It loads the shipped skill `lancedb-suite:lancedb-setup`, checks what is already there, and
sends you one message in your language: what it found, what it will do, and a few optional
choices (web visualizer with Docker or systemd, access from your phone, a daily memory
review, moving technical notes out of MEMORY.md / USER.md). Nothing changes until you answer.

**Or by hand**, the minimum:

    ollama pull nomic-embed-text
    hermes plugins enable lancedb-suite
    hermes config set memory.provider lancedb-suite
    hermes gateway restart

Docs, visualizer and options: https://github.com/3L0935/hermes-lancedb-memory-suite
