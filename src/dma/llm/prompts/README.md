# Prompts

One folder per prompt, one file per version: `<name>/v1.md`, `<name>/v2.md`, ...
Each file is a Jinja template of the user message, referenced in code as `name/vN`.

Never edit a version that a cassette was recorded with: add the next version instead.
A test fails when a cassette's prompt text no longer matches its version file.
