# talaria/ci

Default branch of this fork, holding only CI for Talaria's carry stacks.
It shares no history with upstream; `main` tracks NousResearch/hermes-agent.

- `.github/workflows/build-stack.yml`: build a stack branch's image and push it
  to `ghcr.io/scottatron/hermes-agent:<sha>`.
