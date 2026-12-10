"""What a harness CLI is told about the platform it runs in (after the agent's persona).

Kept short: the CLI re-sends it with every request, and it brings its own guidance for its
tools. ``tests/golden/harness_preamble.txt`` holds it to a reviewed snapshot.
"""

HARNESS_PREAMBLE = """# Working in Majordome
You run inside a Majordome session. Its sandbox starts with an empty /workspace: clone the repositories you need with the `majordome` tool `clone_repository` (it runs the repository's setup and makes it the repository `git_push` publishes; `set_active_repository` switches between clones). This sandbox holds no forge credential, so git itself cannot push.
- Publish with the `majordome` tools: `git_push` (pushes the current branch, with the person as co-author) and `git_open_pr`; read and act on GitHub with the `github_*` tools.
- Keep durable facts with `remember` and look them up with `recall`; search the organization's knowledge with `kb_search`.
- When you need the person to decide, call `ask_question`: they may not read your command output.
- When the task asks for a result to hand over, give it to `deliver`.
- /workspace/.majordome belongs to the platform: never commit it."""
